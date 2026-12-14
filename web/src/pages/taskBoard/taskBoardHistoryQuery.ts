import { authenticatedFetch } from "@/lib/identity";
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
  open: number;
  done: number;
  /** Ended without being done: cancelled or failed. */
  cancelled: number;
  firstAt: string | null;
  lastDoneAt: string | null;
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
  /** Session running time in seconds, recorded at each turn end. */
  active_seconds: number;
  /** First UTC day (YYYY-MM-DD) with recorded running time. */
  active_since: string | null;
  first_day: string;
  last_day: string;
  models: Record<string, ProjectModelUsage>;
}

export interface ProjectUsageResult {
  projects: ProjectUsage[];
  truncated: boolean;
}

/** Per-project usage, or null when the server does not keep the rollup. */
export async function readProjectUsage(
  from?: string,
  to?: string,
): Promise<ProjectUsageResult | null> {
  const params = new URLSearchParams();
  if (from) params.set("from", from);
  if (to) params.set("to", to);
  const query = params.size ? `?${params}` : "";
  const response = await authenticatedFetch(`/v1/me/tasks/project-usage${query}`);
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`Task board request failed: ${response.status}`);
  const payload = (await response.json()) as {
    projects?: ProjectUsage[];
    truncated?: boolean;
  } | null;
  if (!Array.isArray(payload?.projects)) return null;
  return { projects: payload.projects, truncated: Boolean(payload.truncated) };
}

export interface AccountSpend {
  cost_usd: number;
  priced_days: number;
}

/** The caller's whole-account spend over UTC days, or null when not exposed. */
export async function readAccountSpend(from: string, to: string): Promise<AccountSpend | null> {
  const response = await authenticatedFetch(
    `/v1/me/tasks/account-spend?${new URLSearchParams({ from, to })}`,
  );
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`Task board request failed: ${response.status}`);
  const payload = (await response.json()) as { cost_usd?: number; priced_days?: number } | null;
  if (typeof payload?.cost_usd !== "number") return null;
  return { cost_usd: payload.cost_usd, priced_days: Number(payload.priced_days ?? 0) };
}

export const historyTaskEnd = (task: HistoryTask, state: HistoryState) =>
  state === "open"
    ? task.updated
    : (task.progressUpdated ?? task["omnigent.ai:closedSeen"] ?? task.updated);

export const historyTaskArchived = (task: BoardTask) => Boolean(task["omnigent.ai:gone"]);

// ------------------------------------------------------------ summary (history → 汇总)

/** Period switch values, in days, matching the summary's 1 周 … 1 年 options. */
export const summaryPeriods = [7, 28, 84, 182, 365] as const;
export type SummaryPeriod = (typeof summaryPeriods)[number];
export const DEFAULT_SUMMARY_PERIOD: SummaryPeriod = 84;

export type SummaryOutcome = "done" | "failed" | "cancelled";
export const summaryOutcomes: SummaryOutcome[] = ["done", "failed", "cancelled"];

export interface SummaryCountProject {
  project: string;
  closed: number;
  opened: number;
  done: number;
  failed: number;
  cancelled: number;
  groups: number;
  /** Latest close instant in the window, or null when the project did not close. */
  latest: string | null;
}

export interface SummaryCountDay {
  day: string;
  project: string;
  closed: number;
  opened: number;
  done: number;
  failed: number;
  cancelled: number;
}

export interface SummaryCounts {
  closed: number;
  opened: number;
  done: number;
  failed: number;
  cancelled: number;
  /** Distinct series closed in the window; null unless requested with both bounds. */
  groups: number | null;
  projects: SummaryCountProject[];
  /** Present on day-bucket reads. */
  days: SummaryCountDay[];
}

export interface SummaryGroupDay {
  day: string;
  closed: number;
  done: number;
  failed: number;
  cancelled: number;
}

export interface SummaryGroup {
  group: string;
  label: string | null;
  closed: number;
  done: number;
  failed: number;
  cancelled: number;
  latest: string | null;
  days: SummaryGroupDay[];
}

export interface SummaryGroups {
  project: string;
  groups: SummaryGroup[];
}

/** One session's worked span on a task; session metadata comes from the session list. */
export interface ItemSession {
  session: string;
  firstAt: string;
  lastAt: string;
}

/** The browser's offset east of UTC in minutes at *at*, which the counts routes take. */
export const localOffsetMinutes = (at = Date.now()) => -new Date(at).getTimezoneOffset();

export function summaryCountsPath(
  from: number,
  to: number,
  project?: string,
  includeGroups = false,
) {
  const params = new URLSearchParams({
    bucket: "day",
    from: new Date(from).toISOString(),
    to: new Date(to).toISOString(),
    // The range start's offset, not today's: a New York June range keeps -4 in winter.
    tz_offset_minutes: String(localOffsetMinutes(from)),
  });
  if (project) params.set("project", project);
  if (includeGroups) params.set("include_groups", "1");
  return `/v1/me/tasks/counts?${params}`;
}

export const readSummaryCounts = (
  from: number,
  to: number,
  { project, includeGroups }: { project?: string; includeGroups?: boolean } = {},
) => readBoardJson<SummaryCounts>(summaryCountsPath(from, to, project, includeGroups));

export function summaryGroupsPath(project: string, from: number, to: number) {
  return `/v1/me/tasks/summary/groups?${new URLSearchParams({
    project,
    from: new Date(from).toISOString(),
    to: new Date(to).toISOString(),
    tz_offset_minutes: String(localOffsetMinutes(from)),
  })}`;
}

export const readSummaryGroups = (project: string, from: number, to: number) =>
  readBoardJson<SummaryGroups>(summaryGroupsPath(project, from, to));

export const readItemSessions = (source: string, uid: string) =>
  readBoardJson<{ source: string; uid: string; sessions: ItemSession[]; truncated: boolean }>(
    `/v1/me/tasks/item/sessions?${new URLSearchParams({ source, uid })}`,
  );

/** Whole UTC days covering [from, to), as the usage rollups key them. */
export const utcDay = (at: number) => new Date(at).toISOString().slice(0, 10);

/**
 * Every closed task of one project's series in the window, following its cursor
 * (bounded); *truncated* says the bound stopped it early rather than the data.
 */
export async function readSummaryTasks(project: string, group: string, from: number, to: number) {
  const entries: HistoryTask[] = [];
  const seen = new Set<string>();
  let cursor: string | undefined;
  for (let page = 0; page < 10; page += 1) {
    const params = new URLSearchParams({
      project,
      group,
      state: "closed",
      closed_after: new Date(from).toISOString(),
      closed_before: new Date(to).toISOString(),
      limit: "500",
    });
    if (cursor) params.set("cursor", cursor);
    // eslint-disable-next-line no-await-in-loop
    const result = await readBoardJson<{ entries: HistoryTask[]; "omnigent.ai:cursor"?: string }>(
      `/v1/me/tasks?${params}`,
    );
    entries.push(...result.entries);
    const next = result["omnigent.ai:cursor"];
    if (!next) return { entries, truncated: false };
    if (seen.has(next)) return { entries, truncated: true };
    seen.add(next);
    cursor = next;
  }
  return { entries, truncated: true };
}

/** Every local day key between two instants (inclusive of the day holding *from*). */
export function localDayKeys(from: number, to: number): string[] {
  const keys: string[] = [];
  const cursor = new Date(from);
  cursor.setHours(0, 0, 0, 0);
  while (cursor.getTime() < to) {
    keys.push(localDayKey(cursor.getTime()));
    cursor.setDate(cursor.getDate() + 1);
  }
  return keys;
}

export function localDayKey(at: number): string {
  const date = new Date(at);
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
}

/** Local midnight holding *at*, and the following one. */
export function localDayStart(at: number): number {
  const date = new Date(at);
  date.setHours(0, 0, 0, 0);
  return date.getTime();
}

export function localDayEnd(at: number): number {
  const date = new Date(at);
  date.setHours(0, 0, 0, 0);
  date.setDate(date.getDate() + 1);
  return date.getTime();
}

export const DAY_MS = 86_400_000;
