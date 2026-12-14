import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import type { QueryFunctionContext } from "@tanstack/react-query";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import type { BoardTask } from "./taskBoardData";
import { readBoardJson, useBoardReadScope } from "./taskBoardRead";
import { sessionHostId, type BoardSession } from "./taskBoardNative";
import {
  useBoardCadence,
  type BoardDocFilter,
  type DocFilterKind,
  type DocFilterTime,
} from "./taskBoardPreferences";
import { formatDate, t } from "./taskBoardText";

export type DocKind = "html" | "md" | "image" | "pdf" | "other";
export type DocSortOrder = "modified" | "name";

export const DOC_VIEW_MAX_BYTES = 5 * 1024 * 1024;
export const DOC_FILTER_DEBOUNCE_MS = 140;
export const DOC_TASK_PAGE = 50;

export interface DocFileEntry {
  id: string;
  source_id: string;
  uid: string;
  project_key: string;
  group_id: string;
  host: string | null;
  host_id?: string | null;
  name: string;
  path: string;
  host_path?: string | null;
  ext: string;
  kind: DocKind;
  size: number | null;
  modified: string;
  old: boolean;
  version: string | null;
}

export type BoardDocFile = DocFileEntry;

export interface DocTreeHostCount {
  host: string;
  n: number;
}

export interface DocTreeProject {
  project: string;
  name: string | null;
  hosts: DocTreeHostCount[];
  n: number;
  last: string | null;
}

export interface DocTreeProjectsResponse {
  projects: DocTreeProject[];
  total: number;
}

export interface DocTreeSeries {
  group: string;
  name: string | null;
  tasks: number;
  files: number;
  active: boolean;
  last: string | null;
}

export interface DocTreeSeriesResponse {
  project: string;
  name: string | null;
  series: DocTreeSeries[];
}

export interface DocTaskRow {
  source_id: string;
  uid: string;
  key: string | null;
  title: string | null;
  project_key: string | null;
  group_id: string | null;
  closed: boolean;
  archived: boolean;
  n: number;
  last: string;
  outside_window?: boolean;
}

export interface DocBranchCounts {
  tasks: number;
  files: number;
}

export interface DocTasksPage {
  tasks: DocTaskRow[];
  next_cursor: string | null;
  capped: boolean;
  matched: DocBranchCounts;
  closed_matched: DocBranchCounts;
  scope_files: number;
}

export interface DocTaskFilesResponse {
  files: DocFileEntry[];
  capped: boolean;
}

export type DocScope =
  | { kind: "all" }
  | { kind: "project"; project: string }
  | { kind: "series"; project: string; group: string };

export interface DocListFilters {
  q: string;
  suffix: string;
  kind: DocFilterKind;
  since?: string;
  sort: DocSortOrder;
}

export interface DocJumpTarget {
  projectKey?: string;
  groupId?: string;
  sourceId?: string;
  uid?: string;
  fileId?: string;
  closed?: boolean;
  time?: DocFilterTime;
  preset?: BoardDocFilter;
}

export function resolveDocFilters(saved?: BoardDocFilter[]): BoardDocFilter[] {
  if (saved !== undefined) return saved;
  return [
    {
      id: "default-html",
      name: t("docs.presetDefault.html"),
      q: "",
      suffix: "",
      kind: "html",
      time: "7d",
    },
    {
      id: "default-md",
      name: t("docs.presetDefault.md"),
      q: "",
      suffix: "",
      kind: "md",
      time: "7d",
    },
    {
      id: "default-image",
      name: t("docs.presetDefault.image"),
      q: "",
      suffix: "",
      kind: "image",
      time: "7d",
    },
  ];
}

function globToRegExp(pattern: string): RegExp {
  let out = "^";
  for (const ch of pattern) {
    if (ch === "*") out += ".*";
    else if (ch === "?") out += ".";
    else out += ch.replace(/[.+^${}()|[\]\\]/g, "\\$&");
  }
  out += "$";
  return new RegExp(out);
}

/** Mirror server `_suffix_match`: `html` = ext, `_design.md` = name ending, `*`/`?` = glob. */
export function matchesDocSuffix(name: string, ext: string, suffix: string): boolean {
  const tokens = suffix
    .toLowerCase()
    .split(/[\s,，]+/)
    .map((token) => token.trim())
    .filter(Boolean);
  if (tokens.length === 0) return true;
  const lowerName = name.toLowerCase();
  const lowerExt = ext.toLowerCase();
  return tokens.some((token) => {
    if (token.includes("*") || token.includes("?")) {
      return globToRegExp(token).test(lowerName);
    }
    const stripped = token.replace(/^\.+/, "");
    if (/^[a-z0-9]+$/.test(stripped)) {
      return lowerExt === stripped || lowerName.endsWith(`.${stripped}`);
    }
    return lowerName.endsWith(token);
  });
}

export function localMidnightIso(now = Date.now()): string {
  const date = new Date(now);
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).toISOString();
}

export function docTimeSinceIso(time: DocFilterTime, now = Date.now()): string | undefined {
  if (time === "today") return localMidnightIso(now);
  if (time === "7d") return new Date(now - 7 * 86_400_000).toISOString();
  return undefined;
}

export function formatDocBytes(bytes: number | null): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatDocTime(value: string): string {
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp)
    ? formatDate(timestamp, { dateStyle: "medium", timeStyle: "short" })
    : "";
}

export function splitDocKey(key: string | null | undefined): [string, string] | null {
  if (!key || !key.trim()) return null;
  const trimmed = key.trim();
  const match = trimmed.match(/^(.*?)(\d+[a-z]?)$/i);
  return match ? [match[1], match[2]] : ["", trimmed];
}

export function docHostPath(file: Pick<DocFileEntry, "host" | "path">): string {
  return file.host ? `${file.host}:${file.path}` : file.path;
}

export interface PickLiveSessionOptions {
  hostId?: string | null;
  hostAliases?: Readonly<Record<string, string>>;
  workedBy?: readonly { session?: string; host?: string | null }[];
}

export function pickLiveSessionForHost(
  sessions: readonly BoardSession[],
  hostNameOrId: string | null,
  preferredSessionIds: readonly string[] = [],
  hosts: readonly (Pick<SystemStatusHost, "host_id" | "name"> & { state?: string })[] = [],
  options?: PickLiveSessionOptions,
): { session: BoardSession | null; hostId: string | null } {
  const rawLabel = hostNameOrId?.trim() || "";
  const labelLower = rawLabel.toLowerCase();
  const explicitHostId = options?.hostId?.trim() || null;
  if (!rawLabel && !explicitHostId) return { session: null, hostId: null };

  const sessionMap = new Map(sessions.map((s) => [s.id, s]));
  const reverseAliasHostId =
    labelLower && options?.hostAliases
      ? Object.entries(options.hostAliases).find(
          ([, alias]) => alias.trim().toLowerCase() === labelLower,
        )?.[0]
      : undefined;

  let matchedHost =
    (explicitHostId ? hosts.find((host) => host.host_id === explicitHostId) : undefined) ??
    (rawLabel
      ? hosts.find((host) => host.host_id === rawLabel || host.name === rawLabel)
      : undefined) ??
    (labelLower
      ? hosts.find((host) => host.name.trim().toLowerCase() === labelLower)
      : undefined) ??
    (reverseAliasHostId ? hosts.find((host) => host.host_id === reverseAliasHostId) : undefined);

  let workedHostId: string | null = null;
  if (!matchedHost && !explicitHostId && !reverseAliasHostId && labelLower && options?.workedBy) {
    for (const span of options.workedBy) {
      if (span.host?.trim().toLowerCase() !== labelLower || !span.session) continue;
      const workedSession = sessionMap.get(span.session);
      const hid = workedSession ? sessionHostId(workedSession, sessionMap) : undefined;
      if (hid) {
        workedHostId = hid;
        matchedHost = hosts.find((host) => host.host_id === hid);
        break;
      }
    }
  }

  const resolvedHostId =
    matchedHost?.host_id ??
    explicitHostId ??
    reverseAliasHostId ??
    workedHostId ??
    (rawLabel || null);

  if (matchedHost?.state && matchedHost.state !== "online") {
    return { session: null, hostId: matchedHost.host_id };
  }

  const preferred = new Set(preferredSessionIds);
  const hostOnlineOf = (session: BoardSession) =>
    session.hostObservation?.hostOnline ?? session.host_online;
  const runnerOnlineOf = (session: BoardSession) =>
    session.hostObservation?.runnerOnline ?? session.runner_online;

  const candidates = sessions.filter((session) => {
    if (session.archived || session.status === "archived") return false;
    if (hostOnlineOf(session) === false || runnerOnlineOf(session) === false) return false;
    const hostId = sessionHostId(session, sessionMap);
    return (
      (resolvedHostId !== null && hostId === resolvedHostId) ||
      (rawLabel !== "" &&
        (hostId === rawLabel ||
          session.host_id === rawLabel ||
          session.effective_host_id === rawLabel))
    );
  });

  if (candidates.length === 0) {
    return {
      session: null,
      hostId: matchedHost?.host_id ?? explicitHostId ?? reverseAliasHostId ?? workedHostId ?? null,
    };
  }
  candidates.sort((a, b) => {
    const prefDiff = Number(preferred.has(b.id)) - Number(preferred.has(a.id));
    if (prefDiff !== 0) return prefDiff;
    const runnerDiff = Number(runnerOnlineOf(b) === true) - Number(runnerOnlineOf(a) === true);
    if (runnerDiff !== 0) return runnerDiff;
    const runningDiff = Number(b.status === "running") - Number(a.status === "running");
    if (runningDiff !== 0) return runningDiff;
    return (b.updated_at ?? 0) - (a.updated_at ?? 0);
  });
  const chosen = candidates[0]!;
  return {
    session: chosen,
    hostId:
      matchedHost?.host_id ??
      explicitHostId ??
      sessionHostId(chosen, sessionMap) ??
      reverseAliasHostId ??
      workedHostId ??
      null,
  };
}

function appendScopeParams(params: URLSearchParams, scope: DocScope, prefix: "scope" | "within") {
  params.set(prefix, scope.kind);
  if (scope.kind === "project") {
    params.set("project", scope.project);
  } else if (scope.kind === "series") {
    params.set("project", scope.project);
    params.set("group", scope.group);
  }
}

function appendFilterParams(params: URLSearchParams, filters: Omit<DocListFilters, "sort">) {
  if (filters.q.trim()) params.set("q", filters.q.trim());
  if (filters.suffix.trim()) params.set("suffix", filters.suffix.trim());
  if (filters.kind !== "all") params.set("kind", filters.kind);
  if (filters.since) params.set("since", filters.since);
}

export function fetchDocTreeProjects(signal?: AbortSignal) {
  return readBoardJson<DocTreeProjectsResponse>("/v1/me/tasks/files/tree", signal);
}

export function fetchDocTreeSeries(project: string, signal?: AbortSignal) {
  const params = new URLSearchParams({ project });
  return readBoardJson<DocTreeSeriesResponse>(`/v1/me/tasks/files/tree?${params}`, signal);
}

export function fetchDocScopeTasks(
  scope: DocScope,
  filters: Omit<DocListFilters, "sort">,
  closed: boolean,
  focus?: { sourceId: string; uid: string } | null,
  cursor?: string,
  signal?: AbortSignal,
) {
  const params = new URLSearchParams();
  appendScopeParams(params, scope, "scope");
  params.set("closed", String(closed));
  appendFilterParams(params, filters);
  if (focus) {
    params.set("focus_source", focus.sourceId);
    params.set("focus_uid", focus.uid);
  }
  params.set("limit", String(DOC_TASK_PAGE));
  if (cursor) params.set("cursor", cursor);
  return readBoardJson<DocTasksPage>(`/v1/me/tasks/files/tasks?${params}`, signal);
}

export function fetchDocTaskFiles(
  sourceId: string,
  uid: string,
  options?: {
    within?: DocScope;
    filters?: DocListFilters;
  },
  signal?: AbortSignal,
) {
  const params = new URLSearchParams({ source_id: sourceId, uid });
  if (options?.within) appendScopeParams(params, options.within, "within");
  if (options?.filters) {
    appendFilterParams(params, options.filters);
    params.set("order", options.filters.sort);
  }
  return readBoardJson<DocTaskFilesResponse>(`/v1/me/tasks/files?${params}`, signal);
}

export function useDocTreeProjects(enabled = true) {
  const cadence = useBoardCadence();
  const scope = useBoardReadScope();
  return useQuery({
    queryKey: ["taskBoard", "docsTree", scope],
    enabled,
    queryFn: ({ signal }) => fetchDocTreeProjects(signal),
    refetchInterval: cadence,
    retry: false,
  });
}

export function useDocTreeSeries(project: string | null, enabled = true) {
  const cadence = useBoardCadence();
  const scope = useBoardReadScope();
  return useQuery({
    queryKey: ["taskBoard", "docsSeries", scope, project ?? ""],
    enabled: enabled && project !== null,
    queryFn: ({ signal }) => fetchDocTreeSeries(project!, signal),
    refetchInterval: cadence,
    retry: false,
  });
}

export function useDocScopeTasks(
  scope: DocScope,
  filters: Omit<DocListFilters, "sort">,
  closed: boolean,
  focus: { sourceId: string; uid: string } | null,
  enabled = true,
) {
  const readScope = useBoardReadScope();
  const client = useQueryClient();
  const queryKey = [
    "taskBoard",
    "docsTasks",
    readScope,
    scope,
    filters.q,
    filters.suffix,
    filters.kind,
    filters.since ?? "",
    closed,
    focus?.sourceId ?? "",
    focus?.uid ?? "",
  ] as const;
  const query = useInfiniteQuery({
    queryKey,
    enabled,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) =>
      fetchDocScopeTasks(scope, filters, closed, focus, pageParam, signal),
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    retry: false,
  });
  return {
    ...query,
    restart: () => client.resetQueries({ queryKey, exact: true }),
  };
}

export function useDocTaskFiles(
  sourceId: string | null,
  uid: string | null,
  within: DocScope | undefined,
  filters: DocListFilters,
  enabled = true,
) {
  const readScope = useBoardReadScope();
  return useQuery({
    queryKey: [
      "taskBoard",
      "docsTaskFiles",
      readScope,
      sourceId ?? "",
      uid ?? "",
      within,
      filters.q,
      filters.suffix,
      filters.kind,
      filters.since ?? "",
      filters.sort,
    ],
    enabled: enabled && Boolean(sourceId && uid),
    queryFn: ({ signal }) => fetchDocTaskFiles(sourceId!, uid!, { within, filters }, signal),
    retry: false,
  });
}

export function taskDocumentsQuery(readScope: string, sourceId: string, uid: string) {
  return {
    queryKey: ["taskBoard", "taskDocuments", readScope, sourceId, uid] as const,
    queryFn: ({ signal }: QueryFunctionContext) =>
      fetchDocTaskFiles(sourceId, uid, undefined, signal),
    staleTime: 30_000,
    retry: false as const,
  };
}

export function useTaskDocuments(sourceId: string | null, uid: string | null, enabled = true) {
  const readScope = useBoardReadScope();
  return useQuery({
    ...taskDocumentsQuery(readScope, sourceId ?? "", uid ?? ""),
    enabled: enabled && Boolean(sourceId && uid),
  });
}

export function useDocTaskDetail(sourceId: string | null, uid: string | null) {
  const readScope = useBoardReadScope();
  return useQuery({
    queryKey: ["taskBoard", "docsTaskDetail", readScope, sourceId ?? "", uid ?? ""],
    enabled: Boolean(sourceId && uid),
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({ source: sourceId!, uid: uid! });
      return readBoardJson<BoardTask>(`/v1/me/tasks/item?${params}`, signal);
    },
    staleTime: 30_000,
    retry: false,
  });
}
