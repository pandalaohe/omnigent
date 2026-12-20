export const SERVER_LOCATION_PREFIX = "server:";

export interface ParsedServerFolderPath {
  folderId: string;
  relativePath: string;
}

export function isServerFolderPath(path: string | null | undefined): path is `server:${string}` {
  return typeof path === "string" && path.startsWith(SERVER_LOCATION_PREFIX);
}

/**
 * Parse a `server:<folderId>[/<relativePath>]` location string.
 * Returns `null` when the prefix is missing, empty, or contains traversal segments.
 */
export function parseServerFolderPath(
  path: string | null | undefined,
): ParsedServerFolderPath | null {
  if (!isServerFolderPath(path)) return null;
  const rest = path.slice(SERVER_LOCATION_PREFIX.length);
  if (!rest || rest.includes("\0") || rest.includes("\\")) return null;
  const rawSegments = rest.split("/");
  const folderId = rawSegments[0] ?? "";
  if (!folderId || folderId === "." || folderId === "..") return null;
  const relSegments: string[] = [];
  for (const segment of rawSegments.slice(1)) {
    if (!segment) continue;
    if (segment === "." || segment === "..") return null;
    relSegments.push(segment);
  }
  return {
    folderId,
    relativePath: relSegments.join("/"),
  };
}

export function formatServerFolderPath(folderId: string, relativePath = ""): string {
  const cleanRel = relativePath.replace(/^\/+|\/+$/g, "");
  return cleanRel
    ? `${SERVER_LOCATION_PREFIX}${folderId}/${cleanRel}`
    : `${SERVER_LOCATION_PREFIX}${folderId}`;
}

/** Return the parent `server:<id>[/<dir>]` location, or `null` at the folder root. */
export function serverFolderParent(path: string | null | undefined): string | null {
  const parsed = parseServerFolderPath(path);
  if (!parsed || !parsed.relativePath) return null;
  const segments = parsed.relativePath.split("/").filter(Boolean);
  if (segments.length <= 1) return formatServerFolderPath(parsed.folderId);
  return formatServerFolderPath(parsed.folderId, segments.slice(0, -1).join("/"));
}

/** Format a server folder path for tooltip / breadcrumb text using its configured alias. */
export function serverFolderDisplayPath(path: string, alias?: string | null): string {
  const parsed = parseServerFolderPath(path);
  if (!parsed) return path;
  const base = alias?.trim() || parsed.folderId;
  return parsed.relativePath ? `${base}/${parsed.relativePath}` : base;
}

function encodeRelativePath(relativePath: string): string {
  if (!relativePath) return "";
  return relativePath
    .split("/")
    .filter(Boolean)
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

export function serverFoldersListUrl(hostId?: string | null): string {
  if (!hostId) return "/v1/server-folders";
  const query = new URLSearchParams({ host_id: hostId });
  return `/v1/server-folders?${query.toString()}`;
}

export function serverFolderEntriesUrl(
  folderId: string,
  relativePath = "",
  params?: { limit?: number; after?: string | null; order?: "asc" | "desc" },
): string {
  const encodedRel = encodeRelativePath(relativePath);
  const base = `/v1/server-folders/${encodeURIComponent(folderId)}/entries${
    encodedRel ? `/${encodedRel}` : ""
  }`;
  if (!params) return base;
  const query = new URLSearchParams();
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.after) query.set("after", params.after);
  if (params.order) query.set("order", params.order);
  const qs = query.toString();
  return qs ? `${base}?${qs}` : base;
}

export function serverFolderContentUrl(
  folderId: string,
  relativePath: string,
  options?: { download?: boolean },
): string {
  const encodedRel = encodeRelativePath(relativePath);
  const base = `/v1/server-folders/${encodeURIComponent(folderId)}/content${
    encodedRel ? `/${encodedRel}` : ""
  }`;
  return options?.download ? `${base}?download=true` : base;
}

export function serverFolderSettingsUrl(folderId: string): string {
  return `/v1/server-folders/${encodeURIComponent(folderId)}/settings`;
}

export function serverFolderSearchUrl(
  folderId: string,
  relativePath = "",
  params?: { q: string; include?: string; exclude?: string; limit?: number },
): string {
  const encodedRel = encodeRelativePath(relativePath);
  const base = `/v1/server-folders/${encodeURIComponent(folderId)}/search${
    encodedRel ? `/${encodedRel}` : ""
  }`;
  if (!params) return base;
  const query = new URLSearchParams({ q: params.q });
  if (params.include) query.set("include", params.include);
  if (params.exclude) query.set("exclude", params.exclude);
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  return `${base}?${query.toString()}`;
}
