// TanStack Query hooks for the Cmd+P workspace file finder.
//
// Fetches a bounded, .gitignore-aware cached file listing from `/files-index`
// once per open (up to 15,000 files). When the repo fits in that snapshot,
// every keystroke ranks locally with zero round-trips; when a massive repo
// exceeds the snapshot (`has_more`), typed queries also run server-side fuzzy
// ranking against the full cached index. Older runners without `/files-index`
// fall back to `/search`.

import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { isTempConvId } from "@/lib/tempConversationId";
import { isRunnerUnavailable503, useWorkspaceServeable } from "@/hooks/useWorkspaceChangedFiles";

const DEFAULT_ENVIRONMENT_ID = "default";
export const FILE_INDEX_INITIAL_LIMIT = 15_000;
const SERVER_QUERY_LIMIT = 200;
const SERVER_QUERY_DEBOUNCE_MS = 100;

export interface WorkspaceFileIndexItem {
  path: string;
  matched_indices?: number[];
}

export interface WorkspaceFileIndexResponse {
  paths: string[];
  items: WorkspaceFileIndexItem[];
  total: number;
  hasMore: boolean;
  truncated: boolean;
  degraded: boolean;
  unavailable: boolean;
  /** True when the server lacks `/files-index` and callers should fall back to `/search`. */
  unsupported?: boolean;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseMatchedIndices(raw: unknown): number[] | undefined {
  if (raw === undefined) return undefined;
  if (!Array.isArray(raw)) {
    throw new Error("Invalid workspace file index response: matched_indices must be an array");
  }
  const indices: number[] = [];
  for (const idx of raw) {
    if (typeof idx !== "number" || !Number.isInteger(idx) || idx < 0) {
      throw new Error("Invalid workspace file index response: invalid match index");
    }
    indices.push(idx);
  }
  return indices;
}

export function parseFilesIndexPayload(raw: unknown): WorkspaceFileIndexResponse {
  if (!isRecord(raw) || raw.object !== "list" || !Array.isArray(raw.data)) {
    throw new Error("Invalid workspace file index response");
  }
  if (raw.total !== undefined && (typeof raw.total !== "number" || !Number.isFinite(raw.total))) {
    throw new Error("Invalid workspace file index response: total must be a number");
  }
  if (typeof raw.has_more !== "boolean") {
    throw new Error("Invalid workspace file index response: has_more must be a boolean");
  }
  if (typeof raw.truncated !== "boolean") {
    throw new Error("Invalid workspace file index response: truncated must be a boolean");
  }
  if (raw.degraded !== undefined && typeof raw.degraded !== "boolean") {
    throw new Error("Invalid workspace file index response: degraded must be a boolean");
  }

  const items: WorkspaceFileIndexItem[] = [];
  const paths: string[] = [];
  for (const row of raw.data) {
    if (!isRecord(row) || typeof row.path !== "string" || row.path.length === 0) {
      throw new Error("Invalid workspace file index response: row missing path");
    }
    const matchedIndices = parseMatchedIndices(row.matched_indices);
    items.push(
      matchedIndices !== undefined
        ? { path: row.path, matched_indices: matchedIndices }
        : { path: row.path },
    );
    paths.push(row.path);
  }

  return {
    paths,
    items,
    total: typeof raw.total === "number" ? raw.total : items.length,
    hasMore: raw.has_more === true,
    truncated: raw.truncated === true,
    degraded: raw.degraded === true,
    unavailable: false,
  };
}

export function parseLegacySearchPayload(raw: unknown): WorkspaceFileIndexResponse {
  if (!isRecord(raw) || raw.object !== "list" || !Array.isArray(raw.data)) {
    throw new Error("Invalid workspace file search response");
  }
  if (typeof raw.has_more !== "boolean") {
    throw new Error("Invalid workspace file search response: has_more must be a boolean");
  }
  if (raw.truncated !== undefined && typeof raw.truncated !== "boolean") {
    throw new Error("Invalid workspace file search response: truncated must be a boolean");
  }

  const items: WorkspaceFileIndexItem[] = [];
  const paths: string[] = [];
  for (const row of raw.data) {
    if (!isRecord(row) || typeof row.path !== "string" || row.path.length === 0) {
      throw new Error("Invalid workspace file search response: row missing path");
    }
    if (row.type !== "file" && row.type !== "directory") {
      throw new Error("Invalid workspace file search response: invalid entry type");
    }
    if (row.type === "directory") continue;
    items.push({ path: row.path });
    paths.push(row.path);
  }

  return {
    paths,
    items,
    total: items.length,
    hasMore: raw.has_more === true,
    truncated: raw.truncated === true,
    degraded: false,
    unavailable: false,
  };
}

async function fetchFilesIndex(
  conversationId: string,
  { query, limit, signal }: { query?: string; limit: number; signal?: AbortSignal },
): Promise<WorkspaceFileIndexResponse> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (query && query.trim()) params.set("q", query.trim());
  const url = `/v1/sessions/${encodeURIComponent(conversationId)}/resources/environments/${DEFAULT_ENVIRONMENT_ID}/files-index?${params}`;
  const res = await authenticatedFetch(url, { signal });
  if (res.status === 404 || res.status === 405) {
    return {
      paths: [],
      items: [],
      total: 0,
      hasMore: false,
      truncated: false,
      degraded: false,
      unavailable: res.status === 404,
      unsupported: true,
    };
  }
  if (await isRunnerUnavailable503(res)) {
    return {
      paths: [],
      items: [],
      total: 0,
      hasMore: false,
      truncated: false,
      degraded: false,
      unavailable: true,
    };
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const raw: unknown = await res.json();
  return parseFilesIndexPayload(raw);
}

async function fetchLegacyFileSearch(
  conversationId: string,
  query: string,
  signal?: AbortSignal,
): Promise<WorkspaceFileIndexResponse> {
  const params = new URLSearchParams({ q: query.trim(), limit: "500" });
  const url = `/v1/sessions/${encodeURIComponent(conversationId)}/resources/environments/${DEFAULT_ENVIRONMENT_ID}/search?${params}`;
  const res = await authenticatedFetch(url, { signal });
  if (res.status === 404 || (await isRunnerUnavailable503(res))) {
    return {
      paths: [],
      items: [],
      total: 0,
      hasMore: false,
      truncated: false,
      degraded: false,
      unavailable: true,
    };
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const raw: unknown = await res.json();
  return parseLegacySearchPayload(raw);
}

export interface UseWorkspaceFileIndexResult {
  paths: readonly string[];
  serverItems: readonly WorkspaceFileIndexItem[] | null;
  total: number;
  hasMore: boolean;
  truncated: boolean;
  degraded: boolean;
  unavailable: boolean;
  isLoading: boolean;
  isSearchingServer: boolean;
  isError: boolean;
  refetch: () => void;
}

export function useWorkspaceFileIndex(
  rawConversationId: string | null | undefined,
  pathQuery: string,
  { enabled }: { enabled: boolean },
): UseWorkspaceFileIndexResult {
  const conversationId = isTempConvId(rawConversationId) ? null : (rawConversationId ?? null);
  const serveable = useWorkspaceServeable(conversationId ?? undefined);
  const canQuery = enabled && Boolean(conversationId) && serveable !== false;

  const baseQuery = useQuery({
    queryKey: ["workspace-file-index", conversationId],
    queryFn: ({ signal }) =>
      fetchFilesIndex(conversationId!, { limit: FILE_INDEX_INITIAL_LIMIT, signal }),
    enabled: canQuery,
    staleTime: 10_000,
    retry: false,
  });

  const [debouncedQuery, setDebouncedQuery] = useState(pathQuery.trim());
  useEffect(() => {
    const trimmed = pathQuery.trim();
    if (!trimmed) {
      setDebouncedQuery("");
      return;
    }
    const timer = window.setTimeout(() => setDebouncedQuery(trimmed), SERVER_QUERY_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [pathQuery]);

  const needsServerFuzzy =
    canQuery &&
    debouncedQuery.length > 0 &&
    Boolean(baseQuery.data && (baseQuery.data.hasMore || baseQuery.data.truncated));

  const needsLegacyFallback =
    canQuery && debouncedQuery.length > 0 && Boolean(baseQuery.data?.unsupported);

  const serverQuery = useQuery({
    queryKey: ["workspace-file-index-query", conversationId, debouncedQuery],
    queryFn: ({ signal }) =>
      needsLegacyFallback
        ? fetchLegacyFileSearch(conversationId!, debouncedQuery, signal)
        : fetchFilesIndex(conversationId!, {
            query: debouncedQuery,
            limit: SERVER_QUERY_LIMIT,
            signal,
          }),
    enabled: needsServerFuzzy || needsLegacyFallback,
    staleTime: 10_000,
    retry: false,
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[1] === conversationId ? previous : undefined,
  });

  const unavailable =
    serveable === false ||
    (baseQuery.data?.unavailable === true && !needsLegacyFallback) ||
    (needsLegacyFallback && serverQuery.data?.unavailable === true);

  const serverItems =
    (needsServerFuzzy || needsLegacyFallback) &&
    serverQuery.data &&
    !serverQuery.data.unavailable &&
    debouncedQuery === pathQuery.trim() &&
    !serverQuery.isPlaceholderData
      ? serverQuery.data.items
      : null;

  return {
    paths: baseQuery.data?.paths ?? [],
    serverItems,
    total: serverQuery.data?.total ?? baseQuery.data?.total ?? 0,
    hasMore:
      serverItems !== null ? Boolean(serverQuery.data?.hasMore) : Boolean(baseQuery.data?.hasMore),
    truncated: Boolean(serverQuery.data?.truncated || baseQuery.data?.truncated),
    degraded: Boolean(serverQuery.data?.degraded || baseQuery.data?.degraded),
    unavailable,
    isLoading: baseQuery.isLoading,
    isSearchingServer:
      (needsServerFuzzy || needsLegacyFallback) &&
      (serverQuery.isFetching || debouncedQuery !== pathQuery.trim()),
    isError:
      baseQuery.isError || ((needsServerFuzzy || needsLegacyFallback) && serverQuery.isError),
    refetch: () => {
      void baseQuery.refetch();
      if (needsServerFuzzy || needsLegacyFallback) void serverQuery.refetch();
    },
  };
}
