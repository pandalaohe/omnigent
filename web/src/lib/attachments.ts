/**
 * Client-side attachment validation: which files can be attached, and how
 * large each type may be.
 *
 * This mirrors the authoritative server-side checks in
 * omnigent/runtime/content_resolver.py (`attachment_upload_limit`) and the
 * upload route (413 for oversized). Keeping a copy here lets us reject a
 * bad file at paste/drop/pick time — before a slow upload — with a friendly
 * message. The server still enforces; this is UX only. The fixed values below
 * are fallbacks for older servers that do not publish attachment limits.
 */

import type { FilesystemAttachmentsInfo } from "@/lib/capabilities";

/**
 * Fallback per-type upload size limits, in megabytes. Mirrors server defaults.
 *
 * Compressible raster images accept a large upload — the server
 * downscales/re-encodes an oversized one under the provider's per-image limit
 * before storing it, so screenshots and retina captures no longer need to be
 * shrunk by hand. Other image types (SVG, …) can't be shrunk, so they keep the
 * smaller `UNCOMPRESSED_IMAGE_LIMIT_MB` cap (see `validateAttachments`).
 *
 * Current servers publish their configured ceilings through `/v1/info`.
 */
export const ATTACHMENT_SIZE_LIMITS_MB = {
  image: 50,
  pdf: 20,
  text: 10,
  file: 50,
} as const;

// Raster image types the server can compress under the model limit; only these
// get the large fallback image cap. Animated GIFs are routed by path server-side.
const COMPRESSIBLE_IMAGE_MIMES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);

// Image types we don't compress (SVG, …) keep this smaller cap. Mirrors
// IMAGE_UNCOMPRESSED_UPLOAD_BYTES on the server.
const UNCOMPRESSED_IMAGE_LIMIT_MB = 5;

export type AttachmentCategory = keyof typeof ATTACHMENT_SIZE_LIMITS_MB;

/**
 * Server-published attachment size limits in bytes (``GET /v1/info`` →
 * ``attachment_limits``). ``null`` means unlimited; an absent key is not
 * checked. When the whole object is absent (an older server), validation
 * falls back to the fixed ceilings above.
 */
export interface AttachmentLimits {
  upload_bytes?: number | null;
  file_bytes?: number | null;
  session_files?: number | null;
  session_bytes?: number | null;
  image_bytes?: number | null;
  uncompressed_image_bytes?: number | null;
  pdf_bytes?: number | null;
  text_bytes?: number | null;
  /** True when the server routes oversized inline types to filesystem delivery. */
  oversize_to_filesystem?: boolean;
}

export function clipboardFiles(data: DataTransfer | null | undefined): File[] {
  const files: File[] = [];
  for (const item of data?.items ?? []) {
    if (item.kind !== "file") continue;
    const file = item.getAsFile();
    if (file !== null) files.push(file);
  }
  return files;
}

/** Keep unnamed clipboard images consistent before and after upload. */
export function attachmentFilename(file: File): string {
  return file.name || "image.png";
}

const attachmentIds = new WeakMap<File, string>();
let nextAttachmentId = 0;

export function attachmentKey(file: File): string {
  const existing = attachmentIds.get(file);
  if (existing) return existing;
  const id = `attachment-${nextAttachmentId++}`;
  attachmentIds.set(file, id);
  return id;
}

// Text-bearing application/* MIME types (the rest of the text-like surface
// is text/*). Mirrors _TEXT_LIKE_APPLICATION_MIMES on the server.
const TEXT_LIKE_APPLICATION_MIMES = new Set([
  "application/json",
  "application/javascript",
  "application/jsonl",
  "application/x-ndjson",
  "application/x-ipynb+json",
]);

// Text/code extensions whose browser-reported MIME type is often empty or
// wrong (e.g. a .ts file reports video/mp2t, .rs reports nothing). Mirrors
// the code entries in _EXTRA_MIME_TYPES on the server so we accept the same
// files the backend resolves to a text/* type.
const TEXT_CODE_EXTENSIONS = new Set([
  ".txt",
  ".log",
  ".md",
  ".markdown",
  ".csv",
  ".tsv",
  ".json",
  ".jsonl",
  ".ndjson",
  ".yaml",
  ".yml",
  ".toml",
  ".ini",
  ".cfg",
  ".env",
  ".lock",
  ".proto",
  ".graphql",
  ".gql",
  ".html",
  ".htm",
  ".xml",
  ".css",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  ".ts",
  ".tsx",
  ".py",
  ".rb",
  ".go",
  ".rs",
  ".java",
  ".kt",
  ".scala",
  ".swift",
  ".c",
  ".h",
  ".cc",
  ".cpp",
  ".hpp",
  ".cs",
  ".php",
  ".pl",
  ".r",
  ".jl",
  ".lua",
  ".ex",
  ".exs",
  ".erl",
  ".hs",
  ".clj",
  ".dart",
  ".vue",
  ".svelte",
  ".sh",
  ".bash",
  ".zsh",
  ".fish",
  ".sql",
  ".tf",
  ".hcl",
  ".gradle",
  ".dockerfile",
  ".ipynb",
]);

// Archives, Office documents, databases, and MP4, MOV, and WebM videos require
// filesystem tools unless the server reports its own policy. Mirrors
// DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS in omnigent/inner/native_attachments.py.
const DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS = new Set([
  ".zip",
  ".docx",
  ".xlsx",
  ".pptx",
  ".db",
  ".sqlite",
  ".sqlite3",
  ".mp4",
  ".mov",
  ".webm",
]);

// Text/code extensions a browser may not map to a `text/*` type, which then
// greys the file out in the OS picker. `.csv` rides `text/*` everywhere; `.tsv`
// does not, so the filter has to name it.
const UNMAPPED_TEXT_EXTENSIONS = [".tsv"];

/**
 * The attach button's file-picker filter for *policy*, or `undefined` to
 * offer every file when the server delivers all types as files.
 */
export function attachmentAccept(policy?: FilesystemAttachmentsInfo | null): string | undefined {
  if (!policy || policy.all_types) return undefined;
  const extensions = policy ? policy.extensions : [...DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS];
  return [
    "image/*",
    "application/pdf",
    "text/*",
    "application/json",
    ...UNMAPPED_TEXT_EXTENSIONS,
    ...extensions,
  ].join(",");
}

function extensionOf(filename: string): string {
  const dot = filename.lastIndexOf(".");
  return dot >= 0 ? filename.slice(dot).toLowerCase() : "";
}

/**
 * Classify a file into an attachment category for browser validation. The
 * server detects animated GIFs and delivers those by path. Files requiring
 * local tools are identified by extension; other types also use browser MIME.
 */
export function classifyAttachment(
  file: File,
  policy?: FilesystemAttachmentsInfo | null,
): AttachmentCategory | null {
  const type = file.type || "";
  const ext = extensionOf(file.name || "");
  const filesystemExtensions = policy
    ? new Set(policy.extensions)
    : DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS;

  // Match the server even when a browser mislabels a ZIP as text/plain.
  if (filesystemExtensions.has(ext)) return "file";
  // The server's all-types policy also keeps default filesystem types out of inline delivery.
  if (DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS.has(ext)) return policy?.all_types ? "file" : null;
  if (type.startsWith("image/") || ext === ".gif") return "image";
  if (type === "application/pdf" || ext === ".pdf") return "pdf";
  if (
    type.startsWith("text/") ||
    TEXT_LIKE_APPLICATION_MIMES.has(type) ||
    TEXT_CODE_EXTENSIONS.has(ext)
  ) {
    return "text";
  }
  return !policy || policy.all_types ? "file" : null;
}

/** The attachment types *policy* accepts, for rejection messages. */
function supportedAttachmentTypes(policy?: FilesystemAttachmentsInfo | null): string {
  const extensions = policy ? [...policy.extensions].sort() : null;
  const isDefault =
    extensions === null ||
    (extensions.length === DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS.size &&
      extensions.every((ext) => DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS.has(ext)));
  if (isDefault) {
    return "images, PDF, text/code, archives, office documents, databases, and MP4, MOV, and WebM videos";
  }
  if (extensions.length === 0) return "images, PDF, and text/code files";
  return `images, PDF, text/code, and ${extensions.join(", ")} files`;
}

export interface AttachmentValidation {
  /** Files that passed type + size checks. */
  accepted: File[];
  /** Human-readable rejection messages, one per rejected file. */
  errors: string[];
}

/** Human label for a byte limit, e.g. ``2 GB`` / ``50 MB`` / ``900 KB``. */
function formatLimitBytes(bytes: number): string {
  if (bytes >= 1024 ** 3) {
    return `${Math.round(bytes / 1024 ** 3)} GB`;
  }
  if (bytes >= 1024 ** 2) {
    return `${Math.round(bytes / 1024 ** 2)} MB`;
  }
  if (bytes >= 1024) {
    return `${Math.round(bytes / 1024)} KB`;
  }
  return `${bytes} bytes`;
}

/**
 * Effective per-file byte limit, or ``null`` when nothing bounds this file.
 *
 * With ``limits`` the server's published values win: when filesystem delivery
 * is permitted for this file and ``file_bytes`` is published, the unified
 * per-file cap (bounded by ``upload_bytes``) governs every type, because files
 * above the inline budget are delivered by path server-side. When filesystem
 * routing is unavailable (or an older payload omits ``file_bytes``), the
 * category's inline cap applies. Without ``limits`` (an older server), the
 * fixed client ceilings apply.
 */
function limitBytesFor(
  file: File,
  limits: AttachmentLimits | undefined,
  category: AttachmentCategory,
  policy: FilesystemAttachmentsInfo | null,
): number | null {
  const ext = extensionOf(file.name || "");
  const gif = file.type === "image/gif" || ext === ".gif";
  const compressible = COMPRESSIBLE_IMAGE_MIMES.has(file.type || "") || gif;
  if (limits === undefined) {
    // Non-compressible images (SVG, …) can't be shrunk server-side, so they
    // keep the smaller cap; compressible raster images get the large cap.
    const limitMb =
      category === "image" && !compressible
        ? UNCOMPRESSED_IMAGE_LIMIT_MB
        : ATTACHMENT_SIZE_LIMITS_MB[category];
    return limitMb * 1024 * 1024;
  }
  const oversizeToFilesystem = limits.oversize_to_filesystem === true;
  const canRouteByPath =
    policy === null || policy.all_types || (ext !== "" && policy.extensions.includes(ext));
  if (
    limits.file_bytes !== undefined &&
    (category === "file" || (oversizeToFilesystem && canRouteByPath))
  ) {
    const candidates = [limits.file_bytes, limits.upload_bytes].filter(
      (value): value is number => typeof value === "number",
    );
    return candidates.length > 0 ? Math.min(...candidates) : null;
  }
  // The browser cannot know whether a GIF has more than one frame. Static GIFs
  // use the image cap and animations use the filesystem cap, so let the server
  // apply that choice after probing the file. The per-file and request caps
  // still apply to both when the server enforces unified per-file limits.
  if (gif) {
    const gifCaps = [
      oversizeToFilesystem ? limits.file_bytes : undefined,
      limits.upload_bytes,
    ].filter((value): value is number => typeof value === "number");
    return gifCaps.length > 0 ? Math.min(...gifCaps) : null;
  }
  const categoryKey: keyof AttachmentLimits =
    category === "image"
      ? compressible
        ? "image_bytes"
        : "uncompressed_image_bytes"
      : category === "pdf"
        ? "pdf_bytes"
        : category === "text"
          ? "text_bytes"
          : "file_bytes";
  const candidates = [
    limits[categoryKey],
    oversizeToFilesystem ? limits.file_bytes : undefined,
    limits.upload_bytes,
  ].filter((value): value is number => typeof value === "number");
  return candidates.length > 0 ? Math.min(...candidates) : null;
}

/**
 * Split *files* into accepted attachments and rejection messages. A file is
 * rejected when it exceeds the effective size limit — the server's published
 * ``attachment_limits`` when given, else the fixed ceilings above.
 */
export function validateAttachments(
  files: File[],
  policyOrLimits?: FilesystemAttachmentsInfo | AttachmentLimits | null,
  explicitLimits?: AttachmentLimits,
): AttachmentValidation {
  const policy = policyOrLimits && "extensions" in policyOrLimits ? policyOrLimits : null;
  const limits =
    explicitLimits ??
    (policyOrLimits && !("extensions" in policyOrLimits) ? policyOrLimits : undefined);
  const accepted: File[] = [];
  const errors: string[] = [];

  for (const file of files) {
    const name = file.name || "file";
    const category = classifyAttachment(file, policy);
    if (category === null) {
      errors.push(
        `"${name}" can't be attached: only ${supportedAttachmentTypes(policy)} are supported.`,
      );
      continue;
    }
    const limitBytes = limitBytesFor(file, limits, category, policy);
    if (limitBytes !== null && file.size > limitBytes) {
      const limitLabel = category === "file" ? "files" : `${category} files`;
      errors.push(
        `"${name}" is too large — the limit for ${limitLabel} is ${formatLimitBytes(limitBytes)}.`,
      );
      continue;
    }
    accepted.push(file);
  }

  return { accepted, errors };
}
