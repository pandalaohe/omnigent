// TanStack Query wrapper around the resources filesystem file-content endpoint:
// `GET /v1/sessions/{sessionId}/resources/environments/{environmentId}/filesystem/{path}`.
//
// Text files have `encoding: "utf-8"` and return content inline.
// Binary files that cannot be decoded as UTF-8 have `encoding: "base64"`.
// The query is disabled when either `conversationId` or `path` is null/undefined.

import { useEffect, useRef, useState } from "react";
import { Code, ConnectError } from "@connectrpc/connect";
import { replaceEqualDeep, useQuery, useQueryClient } from "@tanstack/react-query";
import { withBasePath } from "@/lib/basePath";
import { isDatabricksWorkspace, isHostRoutingEnabled, resolveMediaUrl } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import {
  isServerFolderPath,
  parseServerFolderPath,
  serverFolderContentUrl,
} from "@/lib/serverFolderPaths";
import { getSessionHost, isHostKeyless } from "@/lib/sessionHost";
import { readVideoResponse } from "@/lib/videoFetch";
import { readFileViaWorkspaceApi } from "@/lib/workspaceApi";
import { isAndroidShell, isIOSShell } from "@/lib/nativeBridge";
import { isTempConvId } from "@/lib/tempConversationId";
import {
  errorHttpStatus,
  isPollingBackoffStatus,
  RECOVERABLE_POLL_BACKOFF_MS,
  useAuthPollingRecovery,
} from "@/hooks/useAuthPollingPaused";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import {
  RunnerOfflineError,
  browseLocationBase,
  browseLocationSegment,
  useWorkspaceServeable,
} from "@/hooks/useWorkspaceChangedFiles";
import { fileWritesSettled } from "@/hooks/useWriteFileContent";
import {
  isPdfFile,
  previewMimeTypeForPath,
  resolveBinaryPreviewKind,
} from "@/shell/codeViewerHelpers";
import {
  PDF_RANGE_CHUNK_SIZE,
  isEmptyContentRangeHeader,
  isStrongEtag,
  parseContentRangeHeader,
  readBoundedRangeBytes,
  type PdfRangeSource,
} from "@/shell/pdfRangeHelpers";
import {
  decodeRangeChunk,
  evictLargeTextFirstScreen,
  getCachedLargeTextFirstScreen,
  isBinaryProbeBytes,
  LARGE_TEXT_FIRST_SCREEN_BYTES,
  largeTextCacheKey,
  largeTextThresholdForPath,
  rememberLargeTextFirstScreen,
  type LargeTextFirstScreen,
  type TextRangeProbeResult,
} from "@/shell/largeTextHelpers";
import { useChatStore } from "@/store/chatStore";

// The primary workspace environment is always "default".  This hook targets
// the primary workspace; pass a different id if terminal environments are needed.
const DEFAULT_ENVIRONMENT_ID = "default";

export interface FileContentResponse {
  object: "session.environment.filesystem.file_content" | "server_folder.file_content";
  path: string;
  content_type: string | null;
  encoding: "utf-8" | "base64";
  content: string;
  bytes: number;
  truncated?: boolean;
}

/**
 * Build the filesystem or server-folder URL for a file.
 *
 * Workspace files reuse the shared browse-location wire form (`browseLocationSegment`,
 * with `?base=host` for outside paths); `server:` locations route directly to
 * `/v1/server-folders/{id}/content/{rel}`.
 */
export function fileEndpointUrl(
  conversationId: string,
  path: string,
  query: Record<string, string> = {},
): string {
  const serverPath = parseServerFolderPath(path);
  if (serverPath) {
    return serverFolderContentUrl(serverPath.folderId, serverPath.relativePath, {
      download: query.download === "true",
    });
  }
  const base = browseLocationBase(path);
  const params = new URLSearchParams(base ? { ...query, base } : query).toString();
  return (
    `/v1/sessions/${encodeURIComponent(conversationId)}` +
    `/resources/environments/${DEFAULT_ENVIRONMENT_ID}/filesystem/${browseLocationSegment(path)}` +
    (params ? `?${params}` : "")
  );
}

function workspaceFileUrl(
  conversationId: string,
  path: string,
  query: Record<string, string> = {},
): string {
  return fileEndpointUrl(conversationId, path, query);
}

/**
 * The host's directly loadable URL for a workspace file's raw bytes, or null
 * when media must be fetched through the authenticated transport instead.
 *
 * A `<video src>` load sends no request headers, so the session host's routing
 * key rides `?omnigent_slice_key=`, as the terminal attach WebSocket does. A
 * host already proven to route keyless is left unkeyed. With the host unknown,
 * returns null so the load goes through `authenticatedFetch`, which recovers
 * from a wrong-replica miss.
 *
 * :param conversationId: The session/conversation ID, e.g. ``"sess_abc123"``.
 * :param path: Workspace-relative, host-absolute, or `server:` file path.
 */
export function workspaceFileMediaUrl(conversationId: string, path: string): string | null {
  if (isServerFolderPath(path)) {
    return resolveMediaUrl(workspaceFileUrl(conversationId, path, { download: "true" }));
  }
  const query: Record<string, string> = { download: "true" };
  const hostId = getSessionHost(conversationId);
  if (isHostRoutingEnabled() && hostId === null) return null;
  if (hostId && !isHostKeyless(hostId)) query.omnigent_slice_key = hostId;
  return resolveMediaUrl(workspaceFileUrl(conversationId, path, query));
}

/**
 * Maximum file size streamed into browser memory for inline image, PDF, and 3D
 * previews (64 MiB). Matches the server's default artifact preview ceiling and
 * sits below the host tunnel's 72 MiB cap; larger files remain downloadable
 * with no size cap.
 */
export const BINARY_PREVIEW_MAX_BYTES = 64 * 1024 * 1024;

/**
 * Maximum compressed archive size previewed in the client-side Office viewer
 * (25 MiB). OOXML files are ZIP-compressed XML + media and expand significantly
 * in browser WASM memory; larger files degrade cleanly to a download link.
 */
export const OFFICE_PREVIEW_MAX_BYTES = 25 * 1024 * 1024;

/** Resolve the default inline binary preview ceiling for `path` and resolved `contentType`. */
export function previewMaxBytesForPath(path: string, contentType?: string | null): number {
  return resolveBinaryPreviewKind(path, contentType) === "office"
    ? OFFICE_PREVIEW_MAX_BYTES
    : BINARY_PREVIEW_MAX_BYTES;
}

// Server `_MAX_READ_BYTES` cap applied when falling back to the JSON endpoint
// for a sleeping runner (host-tunnel read).
const JSON_FALLBACK_MAX_BYTES = 10 * 1024 * 1024;

/** Thrown when a binary preview exceeds its inline preview byte ceiling. */
export class FilePreviewTooLargeError extends Error {
  readonly limitBytes: number;
  readonly actualBytes?: number;
  readonly previewKind?: ReturnType<typeof resolveBinaryPreviewKind>;

  constructor(
    limitBytes: number,
    actualBytes?: number,
    previewKind?: ReturnType<typeof resolveBinaryPreviewKind>,
  ) {
    const limitMiB = Math.round(limitBytes / (1024 * 1024));
    super(`File is too large to preview (${limitMiB} MiB limit).`);
    this.name = "FilePreviewTooLargeError";
    this.limitBytes = limitBytes;
    this.actualBytes = actualBytes;
    this.previewKind = previewKind;
  }
}

/**
 * Thrown when a passive `?download=true&wake=false` request cannot be served by
 * a live runner (runner asleep or predates downloads), signalling the caller to
 * fall back once to the host-backed JSON endpoint.
 */
class RawDownloadUnavailableError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "RawDownloadUnavailableError";
  }
}

export interface BinaryPreviewResponse {
  blob?: Blob;
  /** Range-backed PDF descriptor when the server answered the initial probe with `206`. */
  pdfRange?: PdfRangeSource;
  contentType: string;
  bytes: number;
  /** Content fingerprint so unchanged refetches keep the cached Blob/source identity. */
  fingerprint: string;
  /** True for small UTF-8 text-backed previews (SVG/OBJ/ASCII STL/GLTF) that poll while visible. */
  pollable: boolean;
}

// Keep closed binary previews cached briefly (30 s) rather than TanStack Query's
// default 5 minutes so 64 MiB Blobs release memory promptly after closing a tab.
const BINARY_PREVIEW_GC_MS = 30_000;

// Preview extensions whose files can be UTF-8 text edited on disk while open.
const TEXT_POLLABLE_PREVIEW_EXTENSIONS = new Set(["svg", "obj", "stl", "gltf"]);

function isPollableUtf8Preview(
  path: string,
  chunks: readonly Uint8Array[],
  bytes: number,
): boolean {
  if (bytes > FILE_CONTENT_POLL_MAX_BYTES) return false;
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  if (!TEXT_POLLABLE_PREVIEW_EXTENSIONS.has(ext)) return false;
  for (const chunk of chunks) {
    if (chunk.includes(0)) return false;
  }
  const decoder = new TextDecoder("utf-8", { fatal: true });
  try {
    for (const chunk of chunks) {
      decoder.decode(chunk, { stream: true });
    }
    decoder.decode();
    return true;
  } catch {
    return false;
  }
}

/**
 * Fast synchronous 64-bit (two 32-bit FNV-1a lanes) fingerprint over the byte
 * stream, invariant to how the response is split into chunks. Works on
 * non-secure LAN HTTP where `crypto.subtle` is unavailable and lets
 * `structuralSharing` keep the same `Blob` reference on unchanged refetches.
 */
function fingerprintChunks(
  chunks: readonly Uint8Array[],
  bytes: number,
  contentType: string,
): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x9e3779b1;
  let offset = 0;
  for (const chunk of chunks) {
    const len = chunk.byteLength;
    for (let i = 0; i < len; i++) {
      const b = chunk[i];
      h1 = Math.imul(h1 ^ b, 0x01000193);
      h2 = Math.imul(h2 ^ ((b + offset) & 0xff), 0x85ebca6b);
      offset++;
    }
  }
  return `${bytes}:${contentType}:${(h1 >>> 0).toString(16)}:${(h2 >>> 0).toString(16)}`;
}

function previewAbortError(): DOMException {
  return new DOMException("The file preview request was cancelled.", "AbortError");
}

function cancelResponseBody(response: Response): void {
  void response.body?.cancel().catch(() => {});
}

function httpStatusError(response: Response): Error & { status: number } {
  return Object.assign(new Error(`${response.status} ${response.statusText}`), {
    status: response.status,
  });
}

/**
 * Read a raw `?download=true` response into a `Blob` up to `maxBytes`.
 *
 * Rejects before buffering when `Content-Length` exceeds `maxBytes`, and also
 * counts streamed chunks in case the header is absent or understated. Cancels
 * the underlying stream on overflow or abort.
 */
export async function readBoundedBinaryPreviewResponse(
  res: Response,
  path: string,
  { signal, maxBytes }: { signal?: AbortSignal; maxBytes?: number } = {},
): Promise<BinaryPreviewResponse> {
  const contentType = previewMimeTypeForPath(path, res.headers?.get("content-type"));
  const previewKind = resolveBinaryPreviewKind(path, contentType);
  const effectiveMaxBytes = maxBytes ?? previewMaxBytesForPath(path, contentType);
  const declaredRaw = res.headers?.get("content-length");
  if (declaredRaw !== null && declaredRaw !== undefined && declaredRaw.trim() !== "") {
    const declared = Number(declaredRaw);
    if (Number.isFinite(declared) && declared > effectiveMaxBytes) {
      cancelResponseBody(res);
      throw new FilePreviewTooLargeError(effectiveMaxBytes, declared, previewKind);
    }
  }
  if (signal?.aborted) {
    cancelResponseBody(res);
    throw previewAbortError();
  }

  const reader = res.body?.getReader();
  if (!reader) {
    const rawBlob = await res.blob();
    if (signal?.aborted) throw previewAbortError();
    if (rawBlob.size > effectiveMaxBytes) {
      throw new FilePreviewTooLargeError(effectiveMaxBytes, rawBlob.size, previewKind);
    }
    const blob =
      rawBlob.type === contentType ? rawBlob : rawBlob.slice(0, rawBlob.size, contentType);
    const buf = new Uint8Array(await blob.arrayBuffer());
    return {
      blob,
      contentType,
      bytes: blob.size,
      fingerprint: fingerprintChunks([buf], blob.size, contentType),
      pollable: isPollableUtf8Preview(path, [buf], blob.size),
    };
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
      if (signal?.aborted) throw previewAbortError();
      if (done) break;
      received += value.byteLength;
      if (received > effectiveMaxBytes) {
        // Reject immediately even if cancelling a stalled stream takes time.
        void reader.cancel().catch(() => {});
        throw new FilePreviewTooLargeError(effectiveMaxBytes, undefined, previewKind);
      }
      chunks.push(value);
    }
    /* oxlint-enable no-await-in-loop */
  } finally {
    signal?.removeEventListener("abort", onAbort);
  }
  const blob = new Blob(chunks, { type: contentType });
  return {
    blob,
    contentType,
    bytes: received,
    fingerprint: fingerprintChunks(chunks, received, contentType),
    pollable: isPollableUtf8Preview(path, chunks, received),
  };
}

async function isRunnerUnavailableResponse(res: Response): Promise<boolean> {
  if (res.status !== 503) return false;
  try {
    const payload = (await res.json()) as { error?: { code?: unknown } };
    return payload?.error?.code === "runner_unavailable";
  } catch {
    return false;
  }
}

// Weak ETag validators associated with the exact cached response objects in
// TanStack Query's cache. Using a WeakMap keeps validators scoped per cached
// object (no cross-QueryClient test bleed, GC-collected on eviction) and clears
// them automatically whenever optimistic saves replace the cached object.
const responseEtag = new WeakMap<object, string>();

function recordResponseEtag(target: object, res: Response): void {
  const etag = res.headers?.get("etag")?.trim();
  if (etag) responseEtag.set(target, etag);
}

function conditionalHeadersFor(cached: object | undefined): HeadersInit | undefined {
  const etag = cached ? responseEtag.get(cached) : undefined;
  return etag ? { "If-None-Match": etag } : undefined;
}

function propagateResponseEtag(oldData: unknown, newData: unknown, shared: unknown): void {
  if (!shared || typeof shared !== "object") return;
  if (newData && typeof newData === "object") {
    const nextEtag = responseEtag.get(newData);
    if (nextEtag) {
      responseEtag.set(shared, nextEtag);
      return;
    }
  }
  // If a newer 200 arrived without an ETag (e.g. legacy runner/host), drop any
  // stale validator carried by a structurally-reused object.
  if (oldData !== newData) {
    responseEtag.delete(shared);
  }
}

/**
 * Fetch raw binary bytes for an inline image, PDF, or 3D preview via the
 * existing `?download=true&wake=false` route, avoiding JSON+base64 expansion
 * and main-thread `atob()` decoding without waking an asleep runner.
 *
 * For PDFs, starts with an initial 64 KiB `Range` probe so multi-page PDFs
 * stream on demand via HTTP `206 Partial Content` instead of downloading the
 * entire file up front, falling back cleanly when a server answers `200 OK`.
 */
export async function fetchWorkspaceBinaryPreview(
  conversationId: string,
  path: string,
  {
    signal,
    maxBytes,
    cached,
  }: { signal?: AbortSignal; maxBytes?: number; cached?: BinaryPreviewResponse } = {},
): Promise<BinaryPreviewResponse> {
  const url = workspaceFileUrl(conversationId, path, { download: "true", wake: "false" });
  const headers = conditionalHeadersFor(cached);
  if (isPdfFile(path)) {
    const res = await authenticatedFetch(url, {
      headers: { ...headers, Range: `bytes=0-${PDF_RANGE_CHUNK_SIZE - 1}` },
      signal,
    });
    if (res.status === 304 && cached !== undefined) {
      cancelResponseBody(res);
      recordResponseEtag(cached, res);
      return cached;
    }
    if (res.status === 416) {
      cancelResponseBody(res);
      if (isEmptyContentRangeHeader(res.headers?.get("content-range"))) {
        const emptyResult: BinaryPreviewResponse = {
          blob: new Blob([], { type: "application/pdf" }),
          contentType: "application/pdf",
          bytes: 0,
          fingerprint: "0:application/pdf:empty",
          pollable: false,
        };
        recordResponseEtag(emptyResult, res);
        return emptyResult;
      }
    } else if (!res.ok) {
      if (await isRunnerUnavailableResponse(res)) {
        throw new RawDownloadUnavailableError(`${res.status} ${res.statusText}`);
      }
      cancelResponseBody(res);
      throw httpStatusError(res);
    } else if (res.status === 206) {
      const parsed = parseContentRangeHeader(res.headers?.get("content-range"));
      if (parsed && parsed.start === 0) {
        const rawContentType = res.headers?.get("content-type");
        const resolvedKind = resolveBinaryPreviewKind(path, rawContentType);
        const effectiveMaxBytes = maxBytes ?? previewMaxBytesForPath(path, rawContentType);
        if (parsed.total > effectiveMaxBytes) {
          cancelResponseBody(res);
          throw new FilePreviewTooLargeError(effectiveMaxBytes, parsed.total, resolvedKind);
        }
        const expected = parsed.end - parsed.start + 1;
        const rawEtag = res.headers?.get("etag")?.trim();
        const strongEtag = isStrongEtag(rawEtag) ? rawEtag : undefined;
        const fitsInProbe = parsed.end + 1 >= parsed.total;
        // Multi-chunk ranged assembly requires a strong ETag validator so
        // follow-up ranges cannot splice bytes across same-size replacements.
        if (
          resolvedKind === "pdf" &&
          expected <= PDF_RANGE_CHUNK_SIZE &&
          (fitsInProbe || strongEtag)
        ) {
          let probeRead: { bytes: Uint8Array<ArrayBuffer>; exceeded: boolean } | null = null;
          try {
            probeRead = await readBoundedRangeBytes(res, expected, signal);
          } catch (err) {
            if (signal?.aborted || (err instanceof DOMException && err.name === "AbortError")) {
              throw err;
            }
            // Interrupted partial stream: fall through to one bounded full GET.
          }
          if (probeRead && !probeRead.exceeded && probeRead.bytes.byteLength === expected) {
            const initialBytes = probeRead.bytes;
            const contentType = previewMimeTypeForPath(path, rawContentType);
            const baseFingerprint = fingerprintChunks([initialBytes], parsed.total, contentType);
            const fingerprint = strongEtag ? `${strongEtag}:${baseFingerprint}` : baseFingerprint;
            if (fitsInProbe) {
              const singleResult: BinaryPreviewResponse = {
                blob: new Blob([initialBytes], { type: contentType }),
                contentType,
                bytes: parsed.total,
                fingerprint,
                pollable: false,
              };
              recordResponseEtag(singleResult, res);
              return singleResult;
            }
            const rangeResult: BinaryPreviewResponse = {
              pdfRange: {
                url,
                totalBytes: parsed.total,
                initialBytes,
                chunkSize: PDF_RANGE_CHUNK_SIZE,
                etag: strongEtag,
              },
              contentType,
              bytes: parsed.total,
              fingerprint,
              pollable: false,
            };
            recordResponseEtag(rangeResult, res);
            return rangeResult;
          }
        }
      }
      // Malformed 206, proxy-stripped Content-Range, or non-PDF MIME (e.g. a
      // .pdf symlink targeting an image): cancel partial bytes and retry once.
      cancelResponseBody(res);
    } else if (res.status === 200) {
      const fullProbeResult = await readBoundedBinaryPreviewResponse(res, path, {
        signal,
        maxBytes,
      });
      recordResponseEtag(fullProbeResult, res);
      return fullProbeResult;
    } else {
      cancelResponseBody(res);
      throw new Error(`Unexpected binary preview status: ${res.status}`);
    }

    const fullRes = await authenticatedFetch(url, headers ? { signal, headers } : { signal });
    if (fullRes.status === 304 && cached !== undefined) {
      cancelResponseBody(fullRes);
      recordResponseEtag(cached, fullRes);
      return cached;
    }
    if (!fullRes.ok) {
      if (await isRunnerUnavailableResponse(fullRes)) {
        throw new RawDownloadUnavailableError(`${fullRes.status} ${fullRes.statusText}`);
      }
      cancelResponseBody(fullRes);
      throw httpStatusError(fullRes);
    }
    if (fullRes.status !== 200) {
      cancelResponseBody(fullRes);
      throw new Error(`Unexpected binary preview status: ${fullRes.status}`);
    }
    const fallbackResult = await readBoundedBinaryPreviewResponse(fullRes, path, {
      signal,
      maxBytes,
    });
    recordResponseEtag(fallbackResult, fullRes);
    return fallbackResult;
  }

  const res = await authenticatedFetch(url, headers ? { signal, headers } : { signal });
  if (res.status === 304 && cached !== undefined) {
    cancelResponseBody(res);
    recordResponseEtag(cached, res);
    return cached;
  }
  if (!res.ok) {
    if (await isRunnerUnavailableResponse(res)) {
      throw new RawDownloadUnavailableError(`${res.status} ${res.statusText}`);
    }
    cancelResponseBody(res);
    throw httpStatusError(res);
  }
  const result = await readBoundedBinaryPreviewResponse(res, path, { signal, maxBytes });
  recordResponseEtag(result, res);
  return result;
}

/**
 * A video's bytes for the player, through the host's authenticated transport,
 * typed with its allowlisted video type and capped at the video payload limit.
 */
export async function fetchWorkspaceVideoBlob(
  conversationId: string,
  path: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const res = await authenticatedFetch(
    workspaceFileUrl(conversationId, path, { download: "true" }),
    { signal },
  );
  if (!res.ok) {
    void res.body?.cancel().catch(() => {});
    throw new Error(`${res.status} ${res.statusText}`);
  }
  return readVideoResponse(res, path, { signal });
}

async function fetchFileContentConditional(
  conversationId: string,
  path: string,
  {
    signal,
    cached,
    query = {},
  }: { signal?: AbortSignal; cached?: FileContentResponse; query?: { scope?: FileReadScope } } = {},
): Promise<FileContentResponse> {
  const headers = conditionalHeadersFor(cached);
  const res = await authenticatedFetch(
    workspaceFileUrl(conversationId, path, query),
    headers ? { signal, headers } : { signal },
  );
  if (res.status === 304 && cached !== undefined) {
    if (
      !isServerFolderPath(path) &&
      query.scope &&
      res.headers.get("X-Omnigent-File-Scope") !== query.scope
    ) {
      throw new Error("Workspace-constrained file reads are unavailable");
    }
    recordResponseEtag(cached, res);
    return cached;
  }
  if (!res.ok) throw httpStatusError(res);
  // Older servers ignore scope; automatic previews must fail closed there.
  if (
    !isServerFolderPath(path) &&
    query.scope &&
    res.headers.get("X-Omnigent-File-Scope") !== query.scope
  ) {
    throw new Error("Workspace-constrained file reads are unavailable");
  }
  const data = (await res.json()) as FileContentResponse;
  recordResponseEtag(data, res);
  return data;
}

/**
 * A confined read the server must acknowledge: `workspace` reads only the session's own
 * workspace; `family` reads a host-absolute path from a same-family session's workspace.
 */
export type FileReadScope = "workspace" | "family";

export async function fetchFileContent(
  conversationId: string,
  path: string,
  signal?: AbortSignal,
  options: { scope?: FileReadScope; sshTarget?: string | null } = {},
): Promise<FileContentResponse> {
  const { sshTarget, ...query } = options;
  // The workspace API reads only inside the workspace, so it serves either scope.
  if (!browseLocationBase(path) && !isServerFolderPath(path)) {
    const viaApi = await readFileViaWorkspaceApi(conversationId, path, signal, sshTarget);
    if (viaApi) return viaApi;
  }
  return fetchFileContentViaRest(conversationId, path, signal, query);
}

/** {@link fetchFileContent} through the REST route only, for a caller that already asked the API. */
export async function fetchFileContentViaRest(
  conversationId: string,
  path: string,
  signal?: AbortSignal,
  query: { scope?: FileReadScope } = {},
): Promise<FileContentResponse> {
  return fetchFileContentConditional(conversationId, path, { signal, query });
}

/**
 * Convert a ``FileContentResponse`` into a ``Blob`` with the correct MIME type.
 *
 * Handles both UTF-8 text files and base64-encoded binary files. This is the
 * single source of truth for MIME/encoding handling — callers that already
 * have a response object (e.g. FileViewer) call this directly instead of
 * re-fetching.
 *
 * :param data: The file content response from the filesystem API.
 * :returns: A ``Blob`` suitable for a browser download.
 */
export function fileContentToBlob(data: FileContentResponse): Blob {
  if (data.encoding === "base64") {
    const binary = atob(data.content);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return new Blob([bytes], { type: data.content_type ?? "application/octet-stream" });
  }
  return new Blob([data.content], { type: data.content_type ?? "text/plain" });
}

/**
 * Programmatically trigger a browser file download for the given ``Blob``.
 *
 * Creates a temporary object URL, clicks a synthetic ``<a>`` element to
 * initiate the download, then immediately cleans up both the element and
 * the URL.
 *
 * :param blob: The file data to download.
 * :param filename: The suggested filename presented to the browser's save dialog.
 */
export function triggerBrowserDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  clickDownloadLink(url, filename);
  URL.revokeObjectURL(url);
}

function clickDownloadLink(href: string, filename: string): void {
  const link = document.createElement("a");
  link.href = href;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
}

/**
 * Download a workspace file's complete bytes.
 *
 * Asks the filesystem endpoint for the raw file (`download=true`), which the
 * server streams with no size cap, rather than the viewer's JSON envelope,
 * which is truncated past the server's read cap.
 *
 * In a browser this is a plain same-origin link click: the browser streams the
 * attachment straight to disk and shows it in its download UI at once, and the
 * session cookie or proxy identity header rides along as on any request. The
 * managed embed owns the transport (auth headers, replica routing) and the
 * mobile shells save http(s) downloads outside the WebView's session, so those
 * fetch the bytes through `authenticatedFetch` and hand them over as a Blob,
 * which only surfaces once the whole file has arrived.
 *
 * :param conversationId: The session/conversation ID, e.g. ``"sess_abc123"``.
 * :param path: Workspace-relative file path, e.g. ``"src/main.py"``.
 */
export async function downloadWorkspaceFile(conversationId: string, path: string): Promise<void> {
  const url = workspaceFileUrl(conversationId, path, { download: "true" });
  await downloadApiFile(url, path.split("/").pop() ?? path);
}

/**
 * Save an app API response's bytes as `filename`; see {@link downloadWorkspaceFile}.
 * `typeImageName` adds an image extension from the fetched type; the link path
 * gets the server's `Content-Disposition` name instead.
 */
async function downloadApiFile(
  url: string,
  filename: string,
  typeImageName = false,
): Promise<void> {
  if (!isDatabricksWorkspace() && !isIOSShell() && !isAndroidShell()) {
    // A direct anchor navigation, so it must carry the deployment subpath the
    // fetch paths get for free via hostFetch/authenticatedFetch. Without it a
    // stripping proxy (`/proxy/<port>/`) sends it to the origin root and misses
    // the app. The fetch branch below keeps `url` raw: authenticatedFetch
    // prefixes internally, so passing it prefixed would double the base path.
    clickDownloadLink(withBasePath(url), filename);
    return;
  }
  const res = await authenticatedFetch(url);
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const blob = await res.blob();
  triggerBrowserDownload(blob, typeImageName ? withImageExtension(filename, blob.type) : filename);
}

// The page already holds these bytes, so saving them sends no request.
const IN_MEMORY_IMAGE_SOURCE = /^(?:blob|data):/i;

/** Each savable image type's extensions; the first is the one a name gets. */
const IMAGE_EXTENSIONS_BY_TYPE = new Map<string, readonly string[]>([
  ["image/png", ["png"]],
  ["image/jpeg", ["jpg", "jpeg"]],
  ["image/gif", ["gif"]],
  ["image/webp", ["webp"]],
  ["image/avif", ["avif"]],
  ["image/bmp", ["bmp"]],
  ["image/svg+xml", ["svg"]],
]);

function imageExtensions(type: string): readonly string[] | undefined {
  return IMAGE_EXTENSIONS_BY_TYPE.get(type.split(";")[0].trim().toLowerCase());
}

/**
 * End a save's name in its image type's extension. The name can come from a
 * transcript, so an SVG named `invoice.html` saves as `invoice.html.svg`.
 */
function withImageExtension(name: string, type: string): string {
  const extensions = imageExtensions(type);
  if (!extensions) return name;
  const extension = name.match(/\.([^./\s]+)$/)?.[1].toLowerCase();
  return extension && extensions.includes(extension) ? name : `${name}.${extensions[0]}`;
}

/** The type a `data:` URL declares, e.g. ``"image/png"``; undefined for other sources. */
function dataUrlType(src: string): string | undefined {
  return src.match(/^data:([^;,]*)/i)?.[1];
}

/** Only the app's own API is re-read; anything else would be a new request elsewhere. */
function isAppApiPath(path: string | undefined): path is string {
  return path !== undefined && path.startsWith("/v1/");
}

/** Where to read an on-screen image's bytes from, besides the source it displays. */
export interface ImageDownloadSource {
  /** The app API path the image was read from. */
  apiPath?: string;
  /** The image's bytes, which stay valid after the page revokes its object URL. */
  blob?: Blob;
}

/**
 * Whether {@link downloadImage} can save an on-screen image.
 *
 * :param src: The source the `<img>` displays.
 * :param source: Other places its bytes can be read from.
 */
export function canDownloadImage(
  src: string | undefined,
  { apiPath, blob }: ImageDownloadSource = {},
): boolean {
  // The iOS shell's web view has no download handler, so a save would never land.
  if (src === undefined || isIOSShell()) return false;
  if (blob !== undefined) return true;
  // A browser shows a `data:` image of any `image/*` type it can decode; only
  // types this can name are saved.
  const dataType = dataUrlType(src);
  if (dataType !== undefined) return imageExtensions(dataType) !== undefined;
  return IN_MEMORY_IMAGE_SOURCE.test(src) || isAppApiPath(apiPath);
}

/**
 * Save an on-screen image from held bytes, its `blob:`/`data:` source, or its
 * app API path; never fetches a remote URL.
 *
 * :param src: The source the `<img>` displays.
 * :param filename: The suggested filename for the save dialog.
 * :param source: The held bytes or app API path, e.g. an `apiPath` of
 *     ``"/v1/sessions/s/resources/files/f/content"``.
 */
export async function downloadImage(
  src: string,
  filename: string,
  { apiPath, blob }: ImageDownloadSource = {},
): Promise<void> {
  if (!canDownloadImage(src, { apiPath, blob })) throw new Error("This image can't be downloaded");
  if (blob) {
    triggerBrowserDownload(blob, withImageExtension(filename, blob.type));
    return;
  }
  if (IN_MEMORY_IMAGE_SOURCE.test(src)) {
    clickDownloadLink(src, withImageExtension(filename, dataUrlType(src) ?? ""));
    return;
  }
  if (apiPath) await downloadApiFile(apiPath, filename, true);
}

/** How often an on-screen text file is re-read to show other writers' edits. */
export const FILE_CONTENT_POLL_MS = 2_000;

/** Larger files refresh only when shown again: every poll downloads the whole file. */
export const FILE_CONTENT_POLL_MAX_BYTES = 256 * 1024;

/** While refreshes keep failing transiently, re-check this often. */
export const FILE_CONTENT_FAILING_POLL_MS = 30_000;

/** True when a file read failed because the file no longer exists (404 / 410 / NotFound). */
export function isFileGoneError(error: unknown): boolean {
  const status = errorHttpStatus(error);
  if (status === 404 || status === 410) return true;
  return error instanceof ConnectError && error.code === Code.NotFound;
}

/**
 * Decide how often to re-read an on-screen file.
 *
 * Polls only UTF-8 files up to :data:`FILE_CONTENT_POLL_MAX_BYTES`. Binary
 * previews, large (including truncated) files, and missing files (404 / 410)
 * are skipped until reopened.
 *
 * :param data: The last successful response, or undefined before the first load.
 * :param failing: True when the latest refresh failed after its retries.
 * :param error: Optional latest query error used to stop polling gone files.
 * :returns: The interval in milliseconds, or ``false`` to not poll.
 */
export function fileContentPollInterval(
  data: FileContentResponse | undefined,
  failing: boolean,
  error?: unknown,
): number | false {
  if (data?.encoding !== "utf-8" || data.bytes > FILE_CONTENT_POLL_MAX_BYTES) return false;
  if (failing && isFileGoneError(error)) return false;
  return failing ? FILE_CONTENT_FAILING_POLL_MS : FILE_CONTENT_POLL_MS;
}

/**
 * The query for one file's contents, shared by the viewer and prefetch so a
 * prefetched file opens from the cache.
 */
export function fileContentQuery(serverId: string, path: string, sshTarget?: string | null) {
  return {
    queryKey: ["file-content", serverId, path],
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      await fileWritesSettled(serverId, path);
      // Cancelled while waiting (a newer write started): don't send the read.
      signal.throwIfAborted();
      return fetchFileContent(serverId, path, signal, { sshTarget });
    },
    staleTime: 5_000,
  };
}

/**
 * Decide how often to re-read an on-screen raw binary preview.
 *
 * Mirrors `fileContentPollInterval`: only small UTF-8 text-backed previews
 * (SVG, OBJ, ASCII STL, GLTF up to `FILE_CONTENT_POLL_MAX_BYTES`) poll while
 * visible so external edits appear live; binary images, PDFs, and larger files
 * do not.
 */
export function binaryPreviewPollInterval(
  data: BinaryPreviewResponse | undefined,
  failing: boolean,
  error?: unknown,
): number | false {
  if (!data?.pollable || data.bytes > FILE_CONTENT_POLL_MAX_BYTES) return false;
  if (failing && isFileGoneError(error)) return false;
  return failing ? FILE_CONTENT_FAILING_POLL_MS : FILE_CONTENT_POLL_MS;
}

/**
 * Fetch the content of a workspace file for the given conversation.
 *
 * Disabled (no request made) when `conversationId` or `path` is
 * null / undefined, or when `conversationId` is a client-only temp id.
 *
 * Keeps the viewer current with writes from the agent, other sessions and
 * other processes:
 *   - While `visible`, re-reads at {@link fileContentPollInterval}. Hidden
 *     browser tabs pause.
 *   - Re-reads once when the viewer or its browser tab is shown again, and
 *     when the focused session goes from active (running/waiting) to idle.
 * An unchanged read keeps the cached data, so the editors see no change.
 * Changed content is applied in place by `useMarkdownEditorSync`.
 *
 * :param options.visible: True while the viewer is on screen, e.g. an open
 *     panel in the active viewport.
 * :param options.sshTarget: The host's SSH alias, which the desktop may use to
 *     read a host on another machine directly.
 */
export function useFileContent(
  conversationId: string | undefined,
  path: string | null,
  options: { retry?: boolean; visible?: boolean; sshTarget?: string | null } = {},
) {
  const visible = options.visible ?? false;
  // A `temp:*` id (navigate-first new-chat window) has no server session yet,
  // so never request `/v1/sessions/temp:*/resources/*` for it.
  const serverId = isTempConvId(conversationId) ? undefined : conversationId;
  const focusedId = useChatStore((s) => s.conversationId);
  const sessionStatus = useChatStore((s) => s.sessionStatus);
  const sessionActive =
    !!serverId &&
    serverId === focusedId &&
    (sessionStatus === "running" || sessionStatus === "waiting");
  // Serveable when the runner is online OR (runner offline but) the host can
  // read the workspace from disk — keeps the viewer live while the agent is
  // asleep. `false` only when neither source can answer.
  const isServerFolder = isServerFolderPath(path);
  const serveable = useWorkspaceServeable(serverId);
  const effectiveServeable = isServerFolder || serveable !== false;
  const authPaused = useAuthPollingRecovery(
    ["file-content", serverId, path],
    !!serverId && !!path && effectiveServeable,
  );
  const queryClient = useQueryClient();
  const targetKey = serverId && path ? `${serverId}\0${path}` : null;
  const [goneKey, setGoneKey] = useState<string | null>(null);
  const gonePaused = targetKey !== null && goneKey === targetKey;

  const defaultRetry = queryClient.getDefaultOptions().queries?.retry;
  const retryOption =
    options.retry !== undefined
      ? options.retry
      : defaultRetry === false
        ? false
        : (failureCount: number, error: Error) => {
            if (isFileGoneError(error)) return false;
            if (typeof defaultRetry === "function") return defaultRetry(failureCount, error);
            const maxRetries = typeof defaultRetry === "number" ? defaultRetry : 3;
            return failureCount < maxRetries;
          };

  const query = useQuery({
    ...fileContentQuery(serverId ?? "", path ?? "", options.sshTarget),
    queryFn: async ({ signal }) => {
      await fileWritesSettled(serverId!, path!);
      // Cancelled while waiting (a newer write started): don't send the read.
      signal.throwIfAborted();
      if (!browseLocationBase(path!) && !isServerFolder) {
        const viaApi = await readFileViaWorkspaceApi(serverId!, path!, signal, options.sshTarget);
        if (viaApi) return viaApi;
      }
      const state = queryClient.getQueryState<FileContentResponse>([
        "file-content",
        serverId,
        path,
      ]);
      const cached = state?.status === "success" ? state.data : undefined;
      return fetchFileContentConditional(serverId!, path!, { signal, cached });
    },
    enabled: !!serverId && !!path && effectiveServeable && !gonePaused,
    refetchInterval:
      visible && !authPaused
        ? (q) => {
            const baseInterval = fileContentPollInterval(
              q.state.data,
              q.state.status === "error",
              q.state.error,
            );
            if (baseInterval === false) return false;
            // Missing files (404/410) stop polling above; 409/offline back off to 60 s.
            if (
              q.state.error instanceof RunnerOfflineError ||
              isPollingBackoffStatus(q.state.error, [409])
            ) {
              return Math.max(baseInterval, RECOVERABLE_POLL_BACKOFF_MS);
            }
            return baseInterval;
          }
        : false,
    // Catch up as soon as the browser tab returns, unless the file is gone (404/410).
    refetchOnWindowFocus:
      visible && !authPaused ? (q) => (isFileGoneError(q.state.error) ? false : "always") : false,
    refetchOnReconnect: (q) => !isFileGoneError(q.state.error),
    structuralSharing: (oldData, newData) => {
      const shared = replaceEqualDeep(oldData, newData);
      propagateResponseEtag(oldData, newData, shared);
      return shared;
    },
    retry: retryOption,
  });

  useEffect(() => {
    if (!targetKey) {
      setGoneKey(null);
      return;
    }
    if (query.fetchStatus === "idle" && query.isError && isFileGoneError(query.error)) {
      setGoneKey(targetKey);
    } else if (query.isSuccess) {
      setGoneKey((prev) => (prev === targetKey ? null : prev));
    }
  }, [targetKey, query.fetchStatus, query.isError, query.isSuccess, query.error]);

  const refetchRef = useRef(query.refetch);
  refetchRef.current = query.refetch;
  const prevRef = useRef<{ id: string | undefined; active: boolean; visible: boolean }>({
    id: serverId,
    active: sessionActive,
    visible,
  });
  useEffect(() => {
    const sameSession = prevRef.current.id === serverId;
    const justWentIdle = sameSession && prevRef.current.active && !sessionActive;
    // A hidden viewer doesn't poll, so catch up as soon as it is shown again.
    const justShown = visible && !prevRef.current.visible;
    prevRef.current = { id: serverId, active: sessionActive, visible };
    if ((justWentIdle || justShown) && serverId && path) {
      const stateError = queryClient.getQueryState(["file-content", serverId, path])?.error;
      if (isFileGoneError(stateError)) {
        if (!justShown) return;
        setGoneKey(null);
        if (effectiveServeable) void refetchRef.current();
        return;
      }
      void queryClient.invalidateQueries({
        queryKey: ["file-content", serverId, path],
      });
    }
  }, [serverId, path, sessionActive, visible, effectiveServeable, queryClient]);

  return query;
}

/**
 * Fetch raw bytes for a previewable binary file (image, PDF, or 3D model).
 *
 * Uses the streaming `?download=true` route whenever the runner is online (or
 * liveness is still unknown), eliminating JSON+base64 wire overhead and
 * main-thread `atob()` decoding. When the runner is known-offline but the host
 * can still serve the workspace (asleep session), falls back to the host-backed
 * JSON endpoint so viewing a preview neither wakes the agent nor fails for
 * read-only viewers.
 */
export function useBinaryFilePreview(
  conversationId: string | undefined,
  path: string | null,
  options: { retry?: boolean; visible?: boolean; maxBytes?: number } = {},
) {
  const visible = options.visible ?? false;
  const maxBytes = options.maxBytes;
  const serverId = isTempConvId(conversationId) ? undefined : conversationId;
  const focusedId = useChatStore((s) => s.conversationId);
  const sessionStatus = useChatStore((s) => s.sessionStatus);
  const sessionActive =
    !!serverId &&
    serverId === focusedId &&
    (sessionStatus === "running" || sessionStatus === "waiting");
  const isServerFolder = isServerFolderPath(path);
  const runnerOnline = useSessionRunnerOnline(serverId);
  const serveable = useWorkspaceServeable(serverId);
  const effectiveServeable = isServerFolder || serveable !== false;
  const authPaused = useAuthPollingRecovery(
    ["file-binary-preview", serverId, path],
    !!serverId && !!path && effectiveServeable,
  );
  const queryClient = useQueryClient();
  const targetKey = serverId && path ? `${serverId}\0${path}` : null;
  const [goneKey, setGoneKey] = useState<string | null>(null);
  const gonePaused = targetKey !== null && goneKey === targetKey;

  const defaultRetry = queryClient.getDefaultOptions().queries?.retry;
  const retryOption =
    options.retry === false || defaultRetry === false
      ? false
      : (failureCount: number, error: Error) => {
          if (error instanceof FilePreviewTooLargeError || isFileGoneError(error)) return false;
          if (typeof defaultRetry === "function") return defaultRetry(failureCount, error);
          const maxRetries = typeof defaultRetry === "number" ? defaultRetry : 3;
          return failureCount < maxRetries;
        };

  const fetchJsonFallback = async (
    signal: AbortSignal | undefined,
    cached: BinaryPreviewResponse | undefined,
  ): Promise<BinaryPreviewResponse> => {
    const headers = conditionalHeadersFor(cached);
    const res = await authenticatedFetch(
      workspaceFileUrl(serverId!, path!),
      headers ? { signal, headers } : { signal },
    );
    if (res.status === 304 && cached !== undefined) {
      recordResponseEtag(cached, res);
      return cached;
    }
    if (!res.ok) throw httpStatusError(res);
    const data = (await res.json()) as FileContentResponse;
    const contentType = previewMimeTypeForPath(path!, data.content_type);
    const previewKind = resolveBinaryPreviewKind(path!, contentType);
    if (data.truncated) {
      // Truncated JSON responses report the returned prefix length, not the full file size.
      throw new FilePreviewTooLargeError(JSON_FALLBACK_MAX_BYTES, undefined, previewKind);
    }
    const effectiveMaxBytes = maxBytes ?? previewMaxBytesForPath(path!, contentType);
    if (data.bytes > effectiveMaxBytes) {
      throw new FilePreviewTooLargeError(effectiveMaxBytes, data.bytes, previewKind);
    }
    const blob = fileContentToBlob(data);
    const typedBlob = blob.type === contentType ? blob : blob.slice(0, blob.size, contentType);
    const bytes = new Uint8Array(await typedBlob.arrayBuffer());
    const result: BinaryPreviewResponse = {
      blob: typedBlob,
      contentType,
      bytes: typedBlob.size,
      fingerprint: fingerprintChunks([bytes], typedBlob.size, contentType),
      pollable: data.encoding === "utf-8" && typedBlob.size <= FILE_CONTENT_POLL_MAX_BYTES,
    };
    recordResponseEtag(result, res);
    return result;
  };

  const query = useQuery({
    queryKey: ["file-binary-preview", serverId, path],
    queryFn: async ({ signal }): Promise<BinaryPreviewResponse> => {
      await fileWritesSettled(serverId!, path!);
      signal.throwIfAborted();
      const state = queryClient.getQueryState<BinaryPreviewResponse>([
        "file-binary-preview",
        serverId,
        path,
      ]);
      const cached = state?.status === "success" ? state.data : undefined;
      if (runnerOnline === false && !isServerFolder) {
        // Runner is asleep; use host-backed JSON fallback without waking it.
        return fetchJsonFallback(signal, cached);
      }
      try {
        return await fetchWorkspaceBinaryPreview(serverId!, path!, { signal, maxBytes, cached });
      } catch (error) {
        // Cold open, stale health, or legacy runner without download support:
        // fall back once to host-backed JSON without waking the runner.
        if (error instanceof RawDownloadUnavailableError) {
          return fetchJsonFallback(signal, cached);
        }
        throw error;
      }
    },
    enabled: !!serverId && !!path && effectiveServeable && !gonePaused,
    staleTime: 5_000,
    gcTime: BINARY_PREVIEW_GC_MS,
    refetchInterval:
      visible && !authPaused
        ? (q) => {
            const baseInterval = binaryPreviewPollInterval(
              q.state.data,
              q.state.status === "error",
              q.state.error,
            );
            if (baseInterval === false) return false;
            if (
              q.state.error instanceof RunnerOfflineError ||
              isPollingBackoffStatus(q.state.error, [409])
            ) {
              return Math.max(baseInterval, RECOVERABLE_POLL_BACKOFF_MS);
            }
            return baseInterval;
          }
        : false,
    refetchOnWindowFocus:
      visible && !authPaused ? (q) => (isFileGoneError(q.state.error) ? false : "always") : false,
    refetchOnReconnect: (q) => !isFileGoneError(q.state.error),
    retry: retryOption,
    structuralSharing: (oldData, newData) => {
      const prev = oldData as BinaryPreviewResponse | undefined;
      const next = newData as BinaryPreviewResponse | undefined;
      if (
        prev &&
        next &&
        prev.bytes === next.bytes &&
        prev.contentType === next.contentType &&
        prev.fingerprint === next.fingerprint &&
        prev.pollable === next.pollable &&
        Boolean(prev.pdfRange) === Boolean(next.pdfRange) &&
        prev.pdfRange?.url === next.pdfRange?.url &&
        prev.pdfRange?.totalBytes === next.pdfRange?.totalBytes
      ) {
        propagateResponseEtag(prev, next, prev);
        return prev;
      }
      return newData;
    },
  });

  useEffect(() => {
    if (!targetKey) {
      setGoneKey(null);
      return;
    }
    if (query.fetchStatus === "idle" && query.isError && isFileGoneError(query.error)) {
      setGoneKey(targetKey);
    } else if (query.isSuccess) {
      setGoneKey((prev) => (prev === targetKey ? null : prev));
    }
  }, [targetKey, query.fetchStatus, query.isError, query.isSuccess, query.error]);

  const refetchRef = useRef(query.refetch);
  refetchRef.current = query.refetch;
  const prevRef = useRef<{ id: string | undefined; active: boolean; visible: boolean }>({
    id: serverId,
    active: sessionActive,
    visible,
  });
  useEffect(() => {
    const sameSession = prevRef.current.id === serverId;
    const justWentIdle = sameSession && prevRef.current.active && !sessionActive;
    const justShown = visible && !prevRef.current.visible;
    prevRef.current = { id: serverId, active: sessionActive, visible };
    if ((justWentIdle || justShown) && serverId && path) {
      const stateError = queryClient.getQueryState(["file-binary-preview", serverId, path])?.error;
      if (isFileGoneError(stateError)) {
        if (!justShown) return;
        setGoneKey(null);
        if (serveable !== false) void refetchRef.current();
        return;
      }
      void queryClient.invalidateQueries({
        queryKey: ["file-binary-preview", serverId, path],
      });
    }
  }, [serverId, path, sessionActive, visible, serveable, queryClient]);

  return query;
}

export type { LargeTextFirstScreen, TextRangeProbeResult };

export type LargeTextRangeFetchResult =
  | {
      status: "ok";
      bytes: Uint8Array<ArrayBuffer>;
      start: number;
      end: number;
      totalBytes: number;
      etag?: string;
    }
  | { status: "stale" };

/**
 * Fetch one bounded byte range for `LargeTextViewer` via PRV-005's `?download=true`
 * HTTP `206` route, enforcing `If-Range` so a file mutated on disk returns `"stale"`
 * immediately instead of downloading or splicing mismatched bytes.
 */
export async function fetchLargeTextByteRange(
  url: string,
  start: number,
  end: number,
  {
    etag,
    expectedTotalBytes,
    signal,
  }: { etag: string; expectedTotalBytes: number; signal?: AbortSignal },
): Promise<LargeTextRangeFetchResult> {
  if (start < 0 || end < start || !isStrongEtag(etag) || expectedTotalBytes <= 0) {
    throw new Error(`Invalid byte range request: ${start}-${end}`);
  }
  const headers: Record<string, string> = {
    Range: `bytes=${start}-${end}`,
    "If-Range": etag,
  };
  const res = await authenticatedFetch(url, { headers, signal });
  if (res.status === 200 || res.status === 416) {
    // 200 on an If-Range request (or 416 past EOF) means the file changed on
    // disk; cancel the body immediately so a 50 MB file is never downloaded.
    cancelResponseBody(res);
    return { status: "stale" };
  }
  if (res.status !== 206) {
    cancelResponseBody(res);
    throw new Error(`${res.status} ${res.statusText}`);
  }
  const headerEtag = res.headers?.get("etag")?.trim();
  if (!isStrongEtag(headerEtag) || headerEtag !== etag) {
    cancelResponseBody(res);
    return { status: "stale" };
  }
  const parsed = parseContentRangeHeader(res.headers?.get("content-range"));
  if (!parsed) {
    cancelResponseBody(res);
    throw new Error("Byte range response was missing a valid Content-Range header.");
  }
  if (parsed.total !== expectedTotalBytes) {
    cancelResponseBody(res);
    return { status: "stale" };
  }
  const expectedEnd = Math.min(end, expectedTotalBytes - 1);
  const expected = parsed.end - parsed.start + 1;
  if (parsed.start !== start || parsed.end !== expectedEnd || expected <= 0) {
    cancelResponseBody(res);
    throw new Error("Byte range response did not match requested bounds.");
  }
  const { bytes, exceeded } = await readBoundedRangeBytes(res, expected, signal);
  if (exceeded || bytes.byteLength !== expected) {
    throw new Error("Byte range response size mismatch.");
  }
  return {
    status: "ok",
    bytes,
    start: parsed.start,
    end: parsed.end,
    totalBytes: parsed.total,
    etag: isStrongEtag(headerEtag) ? headerEtag : etag,
  };
}

/**
 * Probe the first 32 KiB of a workspace text file via `?download=true&wake=false`
 * using HTTP `Range: bytes=0-32767`.
 *
 * - Files above the path's threshold (`256 KiB` plain text/log, `2 MiB` code
 *   and previewable formats) with a strong `ETag` return `{ kind: "large-text", source }`
 *   so the viewer paints a read-only first screen in milliseconds without
 *   fetching 10 MiB JSON or mounting Monaco.
 * - Large binary files return `{ kind: "large-binary" }` without downloading 10 MiB.
 * - Small valid UTF-8 files fitting inside the 32 KiB probe (or empty `416 bytes *\/0`)
 *   return `{ kind: "small", fileContent }` (strictly decoded with BOM preserved)
 *   so `useFileContent` resolves from the seeded cache in one single round-trip.
 * - Sleeping runners (`503`), directories (`400`), unexpected `200`s, missing/weak
 *   ETags, invalid UTF-8 small files, or non-text preview MIME symlinks fall back
 *   cleanly to `useFileContent`.
 */
export async function fetchWorkspaceTextRangeProbe(
  conversationId: string,
  path: string,
  { signal, cached }: { signal?: AbortSignal; cached?: LargeTextFirstScreen } = {},
): Promise<TextRangeProbeResult> {
  const url = workspaceFileUrl(conversationId, path, { download: "true", wake: "false" });
  const cacheKey = largeTextCacheKey(conversationId, path);
  const headers: Record<string, string> = {
    Range: `bytes=0-${LARGE_TEXT_FIRST_SCREEN_BYTES - 1}`,
  };
  const sentValidator = cached && isStrongEtag(cached.etag) ? cached.etag : undefined;
  if (sentValidator) {
    headers["If-None-Match"] = sentValidator;
  }

  let res: Response;
  try {
    res = await authenticatedFetch(url, { headers, signal });
  } catch (err) {
    if (signal?.aborted || (err instanceof DOMException && err.name === "AbortError")) {
      throw err;
    }
    if (cached !== undefined) {
      // Preserve an already-mounted large-text view on transient reload errors
      // instead of unmounting it into the ordinary full-file read.
      throw err instanceof Error ? err : new Error(String(err));
    }
    return { kind: "fallback" };
  }

  if (res.status === 304) {
    cancelResponseBody(res);
    const response304Etag = res.headers?.get("etag")?.trim();
    if (
      cached !== undefined &&
      sentValidator !== undefined &&
      (!response304Etag || response304Etag === sentValidator)
    ) {
      rememberLargeTextFirstScreen(cacheKey, cached);
      return { kind: "large-text", source: cached };
    }
    return { kind: "fallback" };
  }

  if (res.status === 416) {
    cancelResponseBody(res);
    if (isEmptyContentRangeHeader(res.headers?.get("content-range"))) {
      evictLargeTextFirstScreen(cacheKey);
      return {
        kind: "small",
        fileContent: {
          object: "session.environment.filesystem.file_content",
          path,
          content_type: res.headers?.get("content-type") ?? "text/plain",
          encoding: "utf-8",
          content: "",
          bytes: 0,
          truncated: false,
        },
      };
    }
    return { kind: "fallback" };
  }

  if (!res.ok) {
    cancelResponseBody(res);
    if (cached !== undefined && res.status >= 500) {
      throw new Error(`${res.status} ${res.statusText}`);
    }
    return { kind: "fallback" };
  }

  const rawContentType = res.headers?.get("content-type");
  // A text-named symlink targeting an image/PDF/3D model must keep the normal
  // MIME-first binary preview routing in CodeViewer.
  if (rawContentType && resolveBinaryPreviewKind(path, rawContentType) !== null) {
    cancelResponseBody(res);
    evictLargeTextFirstScreen(cacheKey);
    return { kind: "fallback" };
  }

  // Unexpected 200 (server ignored Range) or any non-206 status falls back to
  // the regular file-content endpoint without reading an unbounded body.
  if (res.status !== 206) {
    cancelResponseBody(res);
    return { kind: "fallback" };
  }

  const parsed = parseContentRangeHeader(res.headers?.get("content-range"));
  const expected = parsed ? parsed.end - parsed.start + 1 : 0;
  if (!parsed || parsed.start !== 0 || expected <= 0 || expected > LARGE_TEXT_FIRST_SCREEN_BYTES) {
    cancelResponseBody(res);
    return { kind: "fallback" };
  }

  let probeRead: { bytes: Uint8Array<ArrayBuffer>; exceeded: boolean };
  try {
    probeRead = await readBoundedRangeBytes(res, expected, signal);
  } catch (err) {
    if (signal?.aborted || (err instanceof DOMException && err.name === "AbortError")) {
      throw err;
    }
    return { kind: "fallback" };
  }
  if (probeRead.exceeded || probeRead.bytes.byteLength !== expected) {
    return { kind: "fallback" };
  }

  const threshold = largeTextThresholdForPath(path);
  const isEof = parsed.end + 1 >= parsed.total;
  const isBinary = isBinaryProbeBytes(probeRead.bytes, isEof);

  if (isBinary) {
    evictLargeTextFirstScreen(cacheKey);
    if (parsed.total > threshold) {
      return { kind: "large-binary" };
    }
    return { kind: "fallback" };
  }

  if (parsed.total <= threshold) {
    evictLargeTextFirstScreen(cacheKey);
    if (isEof) {
      // Strictly validate the entire small body (not just the 8 KiB sniff
      // window) and preserve a leading BOM so seeded editor bytes match the
      // existing file-content endpoint identically.
      if (probeRead.bytes.includes(0)) {
        return { kind: "fallback" };
      }
      try {
        const content = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(
          probeRead.bytes,
        );
        return {
          kind: "small",
          fileContent: {
            object: "session.environment.filesystem.file_content",
            path,
            content_type: rawContentType,
            encoding: "utf-8",
            content,
            bytes: parsed.total,
            truncated: false,
          },
        };
      } catch {
        return { kind: "fallback" };
      }
    }
    return { kind: "small" };
  }

  // Follow-up Range requests rely on strong ETag + If-Range revision safety.
  const rawEtag = res.headers?.get("etag")?.trim();
  if (!isStrongEtag(rawEtag)) {
    evictLargeTextFirstScreen(cacheKey);
    return { kind: "fallback" };
  }

  const decoded = decodeRangeChunk(probeRead.bytes, {
    isStartOfFile: true,
    isEof: false,
    trimIncompleteLastLine: true,
  });
  const nextByteOffset =
    decoded.consumedBytes > 0 ? decoded.consumedBytes : probeRead.bytes.byteLength;
  const source: LargeTextFirstScreen = {
    url,
    totalBytes: parsed.total,
    initialText: decoded.text,
    initialEndsWithNewline: decoded.endsWithNewline,
    nextByteOffset,
    etag: rawEtag,
  };
  rememberLargeTextFirstScreen(cacheKey, source);
  return { kind: "large-text", source };
}

/**
 * Probe a workspace text file's initial 32 KiB via HTTP Range (`206`) before
 * firing the full JSON `useFileContent` query.
 *
 * Reuses the 32-entry first-screen LRU as `placeholderData` so reopening a
 * recent large log paints immediately on frame 0 while revalidating via
 * `If-None-Match`. Seeds `["file-content", serverId, path]` when a small file
 * (`<= 32 KiB` or empty) completes in the probe itself.
 */
export function useLargeTextPreview(
  conversationId: string | undefined,
  path: string | null,
  options: { visible?: boolean } = {},
) {
  const isServerFolder = isServerFolderPath(path);
  const serverId = isTempConvId(conversationId) ? undefined : conversationId;
  const runnerOnline = useSessionRunnerOnline(serverId);
  const serveable = useWorkspaceServeable(serverId);
  const queryClient = useQueryClient();
  const cacheKey = serverId && path ? largeTextCacheKey(serverId, path) : null;
  const lruHit = cacheKey ? getCachedLargeTextFirstScreen(cacheKey) : undefined;
  const cachedFileContent =
    serverId && path
      ? queryClient.getQueryData<FileContentResponse>(["file-content", serverId, path])
      : undefined;
  const hasCachedFileContent =
    cachedFileContent !== undefined &&
    !cachedFileContent.truncated &&
    cachedFileContent.bytes <= largeTextThresholdForPath(path!);

  const enabled =
    !!serverId &&
    !!path &&
    (isServerFolder || (serveable !== false && runnerOnline !== false)) &&
    !hasCachedFileContent;

  return useQuery<TextRangeProbeResult>({
    queryKey: ["file-large-text-probe", serverId, path],
    queryFn: async ({ signal }) => {
      await fileWritesSettled(serverId!, path!);
      signal.throwIfAborted();
      const cachedSource = cacheKey ? getCachedLargeTextFirstScreen(cacheKey) : undefined;
      const result = await fetchWorkspaceTextRangeProbe(serverId!, path!, {
        signal,
        cached: cachedSource,
      });
      if (result.kind === "small" && result.fileContent) {
        queryClient.setQueryData<FileContentResponse>(
          ["file-content", serverId, path],
          result.fileContent,
          { updatedAt: Date.now() },
        );
      }
      return result;
    },
    enabled,
    staleTime: 5_000,
    gcTime: BINARY_PREVIEW_GC_MS,
    retry: false,
    refetchOnWindowFocus: options.visible ? "always" : false,
    placeholderData: enabled && lruHit ? { kind: "large-text", source: lruHit } : undefined,
  });
}
