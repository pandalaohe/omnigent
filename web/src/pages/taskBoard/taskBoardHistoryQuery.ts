import { authenticatedFetch } from "@/lib/identity";
import type { ClosedDay } from "./taskBoardActivityData";
import { localDay } from "./taskBoardActivityData";
import { readBoardJson, type BoardTask } from "./taskBoardData";

export const HISTORY_PAGE_SIZE = 20;
export const historyStates = ["closed", "done", "cancelled", "open"] as const;
export const historyRanges = ["all", "24h", "7d", "30d", "90d", "365d"] as const;
export const historySortColumns = ["end", "key", "project"] as const;
export type HistoryState = (typeof historyStates)[number];
export type HistoryRange = (typeof historyRanges)[number];
export type HistorySort = "relevance" | (typeof historySortColumns)[number];
export type HistoryDirection = "asc" | "desc";

const HOUR = 3_600_000;
const rangeHours: Record<Exclude<HistoryRange, "all">, number> = {
  "24h": 24,
  "7d": 24 * 7,
  "30d": 24 * 30,
  "90d": 24 * 90,
  "365d": 24 * 365,
};

export interface HistoryFilters {
  q: string;
  project: string;
  series: string;
  state: HistoryState;
  range: HistoryRange;
  host: string;
  agent: string;
}

export const emptyHistoryFilters: HistoryFilters = {
  q: "",
  project: "",
  series: "",
  state: "closed",
  range: "all",
  host: "",
  agent: "",
};

export const historyPresets = {
  recentDone: { state: "done", range: "24h" },
  weekDone: { state: "done", range: "7d" },
  open: { state: "open", range: "all" },
  cancelled: { state: "cancelled", range: "30d" },
} as const satisfies Record<string, Pick<HistoryFilters, "state" | "range">>;

/** A submitted query: filters plus the time the range was anchored and the sort. */
export interface HistoryRequest {
  filters: HistoryFilters;
  anchoredAt: number;
  sort: HistorySort;
  dir: HistoryDirection;
}

export type HistoryTask = BoardTask & {
  "omnigent.ai:project"?: string;
  "omnigent.ai:relevance"?: number;
};

export interface HistorySearchPage {
  entries: HistoryTask[];
  more: boolean;
  cursor?: string;
}

/** A search term must be bounded by another filter so the server reads one index range. */
export const historyNeedsBound = (filters: HistoryFilters) =>
  Boolean(filters.q.trim()) &&
  !filters.project &&
  !filters.series &&
  !filters.host &&
  !filters.agent &&
  filters.range === "all";

export const defaultHistorySort = (filters: HistoryFilters): HistorySort =>
  filters.q.trim() ? "relevance" : "end";

export const defaultHistoryDirection = (sort: HistorySort): HistoryDirection =>
  sort === "key" || sort === "relevance" ? "asc" : "desc";

export function historySearchPath(request: HistoryRequest, cursor?: string) {
  const { filters } = request;
  const params = new URLSearchParams();
  const term = filters.q.trim();
  if (term) params.set("q", term);
  if (filters.project) params.set("project", filters.project);
  if (filters.series) params.set("series", filters.series);
  params.set("state", filters.state);
  if (filters.range !== "all")
    params.set(
      "from",
      new Date(request.anchoredAt - rangeHours[filters.range] * HOUR).toISOString(),
    );
  if (filters.host) params.set("host", filters.host);
  if (filters.agent) params.set("agent", filters.agent);
  params.set("sort", request.sort);
  params.set("dir", request.dir);
  params.set("limit", String(HISTORY_PAGE_SIZE));
  if (cursor) params.set("cursor", cursor);
  return `/v1/me/tasks/search?${params}`;
}

export const readHistoryPage = (request: HistoryRequest, cursor?: string) =>
  readBoardJson<HistorySearchPage>(historySearchPath(request, cursor));

export interface HistoryOptions {
  hosts: string[];
  agents: string[];
  series?: string[];
}

export const readHistoryOptions = () =>
  readBoardJson<HistoryOptions>("/v1/me/tasks/search/options");

export interface ProjectSummaryRow {
  project: string;
  opened: number;
  closed: number;
  open: number;
  firstAt: string | null;
  lastClosedAt: string | null;
}

export const readProjectSummary = () =>
  readBoardJson<{ projects: ProjectSummaryRow[] }>("/v1/me/tasks/summary");

export interface ProjectModelUsage {
  cost_usd: number;
  total_tokens: number;
}

export interface ProjectUsage {
  project_id: string;
  cost_usd: number;
  input_tokens: number;
  cached_tokens: number;
  cache_write_tokens: number;
  output_tokens: number;
  total_tokens: number;
  first_day: string;
  last_day: string;
  models: Record<string, ProjectModelUsage>;
}

export interface ProjectUsageResult {
  projects: ProjectUsage[];
  truncated: boolean;
}

/** Per-project usage, or null when the server does not keep the rollup. */
export async function readProjectUsage(): Promise<ProjectUsageResult | null> {
  const response = await authenticatedFetch("/v1/me/tasks/project-usage");
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`Task board request failed: ${response.status}`);
  const payload = (await response.json()) as {
    projects?: ProjectUsage[];
    truncated?: boolean;
  } | null;
  if (!Array.isArray(payload?.projects)) return null;
  return { projects: payload.projects, truncated: Boolean(payload.truncated) };
}

export interface ProjectCountHour {
  hour: string;
  project: string;
  closed: number;
  opened: number;
}

export const readProjectCounts = (from: number) =>
  readBoardJson<{ hours: ProjectCountHour[] }>(
    `/v1/me/tasks/counts?from=${encodeURIComponent(new Date(from).toISOString())}`,
  );

/** Hourly UTC closing counts folded into local days, keyed by project like a chart source. */
export function projectClosedDays(hours: ProjectCountHour[]): ClosedDay[] {
  const days = new Map<string, ClosedDay>();
  for (const row of hours) {
    if (!row.closed) continue;
    const day = localDay(Date.parse(row.hour));
    const key = day + "\n" + row.project;
    const found = days.get(key);
    if (found) found.closed += row.closed;
    else days.set(key, { day, source: row.project, closed: row.closed });
  }
  return [...days.values()].sort((a, b) => a.day.localeCompare(b.day));
}

export const historyTaskEnd = (task: HistoryTask, state: HistoryState) =>
  state === "open"
    ? task.updated
    : (task.progressUpdated ?? task["omnigent.ai:closedSeen"] ?? task.updated);

export const historyTaskArchived = (task: BoardTask) => Boolean(task["omnigent.ai:gone"]);
