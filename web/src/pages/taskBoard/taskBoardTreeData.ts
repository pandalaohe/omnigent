import { useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import type { BoardTask } from "./taskBoardData";
import { readBoardJson } from "./taskBoardRead";
import { useBoardCadence } from "./taskBoardPreferences";
import { markLookupSummary, type TaskRef } from "./taskBoardCardData";

export interface TreeSeriesNode {
  id: string;
  name: string | null;
  open: number;
  activeOpen: number | null;
  shelved: number | null;
  now: number | null;
  wait: number | null;
  run: number | null;
}

export interface TreeProjectNode {
  key: string;
  name: string | null;
  open: number;
  activeOpen: number | null;
  shelved: number | null;
  now: number | null;
  wait: number | null;
  run: number | null;
  nowComputed: boolean;
  series: TreeSeriesNode[];
}

export interface SeriesDoneSummary {
  within7d: number;
  within30d: number;
  hasOlder: boolean;
}

export interface TaskBoardTreePayload {
  asOf: string;
  openProject: string | null;
  openGroup: string | null;
  projects: TreeProjectNode[];
  seriesDone: SeriesDoneSummary | null;
}

interface TaskListPage {
  entries: BoardTask[];
  updated?: string;
  "omnigent.ai:cursor"?: string;
}

const MAX_SCOPE_PAGES = 2;

export function useTaskBoardTree(
  project: string | null,
  group: string | null,
  enabled = true,
  viewerScope?: string | null,
) {
  const cadence = useBoardCadence();
  return useQuery({
    queryKey: [
      "taskBoard",
      "tree",
      project,
      group,
      ...(viewerScope === undefined ? [] : [viewerScope]),
    ],
    enabled: enabled && viewerScope !== null,
    queryFn: (context) => {
      if (viewerScope === null) throw new Error("Task board viewer is unresolved");
      const params = new URLSearchParams();
      if (project !== null) params.set("project", project);
      if (project !== null && group !== null) params.set("group", group);
      const query = params.toString();
      return readBoardJson<TaskBoardTreePayload>(
        query ? `/v1/me/tasks/tree?${query}` : "/v1/me/tasks/tree",
        viewerScope === undefined ? undefined : context.signal,
      );
    },
    placeholderData: (previous, query) =>
      query?.queryKey[4] === viewerScope ? previous : undefined,
    refetchInterval: cadence,
    refetchOnWindowFocus: false,
    retry: false,
  });
}

/** Read open tasks for the selected project or series (bounded to at most 2 indexed pages). */
export function useScopeOpenTasks(project: string | null, group: string | null, enabled = true) {
  const cadence = useBoardCadence();
  return useQuery({
    queryKey: ["taskBoard", "scopeOpen", project, group],
    enabled: enabled && project !== null,
    queryFn: async (): Promise<{ tasks: BoardTask[]; truncated: boolean }> => {
      const tasks: BoardTask[] = [];
      let cursor: string | undefined;
      const seen = new Set<string>();
      for (let page = 0; page < MAX_SCOPE_PAGES; page++) {
        const params = new URLSearchParams({ state: "open", order: "scope", limit: "200" });
        if (project !== null) params.set("project", project);
        if (group !== null) params.set("group", group);
        if (cursor) params.set("cursor", cursor);
        // eslint-disable-next-line no-await-in-loop
        const result = await readBoardJson<TaskListPage>(`/v1/me/tasks?${params}`);
        tasks.push(...result.entries);
        cursor = result["omnigent.ai:cursor"];
        if (!cursor || seen.has(cursor)) {
          return { tasks, truncated: false };
        }
        seen.add(cursor);
      }
      return { tasks, truncated: Boolean(cursor) };
    },
    refetchInterval: cadence,
    refetchOnWindowFocus: false,
    retry: false,
  });
}

export async function fetchSeriesDonePage({
  project,
  group,
  closedAfter,
  closedBefore,
  cursor,
  limit = 10,
}: {
  project: string;
  group: string;
  closedAfter: string;
  closedBefore?: string;
  cursor?: string;
  limit?: number;
}): Promise<{ entries: BoardTask[]; nextCursor?: string }> {
  const params = new URLSearchParams({
    project,
    group,
    state: "closed",
    order: "closed",
    closed_after: closedAfter,
    limit: String(limit),
  });
  if (closedBefore) params.set("closed_before", closedBefore);
  if (cursor) params.set("cursor", cursor);
  const page = await readBoardJson<TaskListPage>(`/v1/me/tasks?${params}`);
  return {
    entries: page.entries,
    nextCursor: page["omnigent.ai:cursor"],
  };
}

/** First 10 closed items within the 30-day window for a selected series. */
export function useSeriesDoneInitial(
  project: string | null,
  group: string | null,
  monthCutoffIso: string,
  enabled = true,
) {
  return useQuery({
    queryKey: ["taskBoard", "seriesDoneInitial", project, group, monthCutoffIso],
    enabled: enabled && project !== null && group !== null,
    queryFn: () =>
      fetchSeriesDonePage({
        project: project!,
        group: group!,
        closedAfter: monthCutoffIso,
        limit: 10,
      }),
    refetchOnWindowFocus: false,
    retry: false,
  });
}

function parseRef(id: string | null): TaskRef | null {
  if (!id) return null;
  try {
    const parsed = JSON.parse(id) as unknown;
    if (
      Array.isArray(parsed) &&
      parsed.length === 2 &&
      typeof parsed[0] === "string" &&
      typeof parsed[1] === "string"
    ) {
      return { source: parsed[0], uid: parsed[1] };
    }
  } catch {
    return null;
  }
  return null;
}

/** Resolve one parent task and its direct child summaries across projects by primary key. */
export function useParentFamily(parentId: string | null, enabled = true) {
  const ref = parseRef(parentId);
  return useQuery({
    queryKey: ["taskBoard", "parentFamily", ref?.source ?? null, ref?.uid ?? null],
    enabled: enabled && Boolean(ref),
    queryFn: async (): Promise<{ parent: BoardTask | null; children: BoardTask[] }> => {
      if (!ref) return { parent: null, children: [] };
      const params = new URLSearchParams({ source: ref.source, uid: ref.uid });
      const parent = await readBoardJson<BoardTask>(`/v1/me/tasks/item?${params}`);
      const childRefs: TaskRef[] = [];
      const seen = new Set<string>();
      for (const [key, entry] of Object.entries(parent.relatedTo ?? {})) {
        if (!entry?.relation?.child) continue;
        const target = parent["omnigent.ai:relatedTargets"]?.[key];
        if (!target) continue;
        const id = JSON.stringify([target.source, target.uid]);
        if (seen.has(id)) continue;
        seen.add(id);
        childRefs.push({ source: target.source, uid: target.uid });
      }
      if (!childRefs.length) return { parent, children: [] };
      const response = await authenticatedFetch("/v1/me/tasks/lookup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refs: childRefs.slice(0, 50) }),
      });
      if (!response.ok) return { parent, children: [] };
      const { entries } = (await response.json()) as { entries: BoardTask[] };
      entries.forEach(markLookupSummary);
      return { parent, children: entries };
    },
    refetchOnWindowFocus: false,
    retry: false,
  });
}
