import { useBoardCadence } from "./taskBoardPreferences";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { readPinnedSources, type SourceCache, type SourcePin } from "./taskBoardSnapshotData";
import { readBoardJson } from "./taskBoardRead";
import type { TaskDisplay } from "./taskBoardDisplay";

export type TaskProgress = "needs-action" | "in-process" | "completed" | "failed" | "cancelled";
export interface BoardTask {
  "omnigent.ai:sourceDisplay"?: TaskDisplay;
  uid: string;
  title?: string;
  progress?: TaskProgress;
  created?: string;
  updated?: string;
  sequence?: number;
  progressUpdated?: string;
  start?: string;
  due?: string;
  timeZone?: string;
  description?: string;
  percentComplete?: number;
  participants?: Record<
    string,
    { name?: string; roles: Record<string, boolean>; progress?: TaskProgress }
  >;
  keywords?: Record<string, boolean>;
  recurrenceRules?: unknown[];
  "omnigent.ai:source": string;
  "omnigent.ai:project"?: string;
  "omnigent.ai:sourceGeneration"?: string;
  "omnigent.ai:key"?: string;
  "omnigent.ai:group"?: { id: string; name?: string; description?: string };
  "omnigent.ai:next"?: string;
  "omnigent.ai:owner"?: string;
  "omnigent.ai:actions"?: unknown;
  "omnigent.ai:sourceState"?: string;
  "omnigent.ai:resolution"?: string;
  "omnigent.ai:relatedTargets"?: Record<string, { source: string; uid: string }>;
  "omnigent.ai:unresolved"?: string[];
  /** Item read only: progress and close time of each resolved relation. */
  "omnigent.ai:relationStates"?: Record<string, { progress: string; closed?: string }>;
  /** Reported checklist; on a closed task, the list as it stood at close. */
  "omnigent.ai:checklist"?: { state: string; text: string }[];
  "omnigent.ai:groupId"?: string;
  "omnigent.ai:closedSeen"?: string;
  "omnigent.ai:gone"?: string | boolean | { at: string };
  "omnigent.ai:waiting"?: { on: string; note?: string; since?: string };
  "omnigent.ai:workedBy"?: {
    session: string;
    from: string;
    to?: string;
    agent?: string;
    host?: string;
  }[];
  "omnigent.ai:sourceFields"?: Record<string, { label: string; value: string }>;
  "omnigent.ai:history"?: TaskHistory[];
  relatedTo?: Record<string, { relation: Record<string, boolean> }>;
  links?: Record<string, { href: string; rel?: string; title?: string }>;
}
export interface TaskHistoryChecklistItem {
  id?: string | null;
  text: string;
  done?: boolean;
  state?: string;
  actor?: string | null;
  at?: number | null;
  evidence?: string | null;
}
export interface TaskHistory {
  id: string;
  time: string;
  kind: string;
  label?: string;
  note?: string;
  actor?: string;
  field?: string;
  from?: string;
  to?: string;
  checklist?: TaskHistoryChecklistItem[];
}
export interface TaskSource {
  snapshot?: SourcePin;
  id: string;
  name: string | null;
  source: string | null;
  created?: string;
  last_write?: {
    time: string;
    applied?: number;
    unchanged?: number;
    held?: number;
    gone?: number;
    history_added?: number;
  } | null;
  counts?: { open: number; closed: number; gone: number } | null;
  issues?: {
    code: string;
    path?: string;
    params?: Record<string, string | number>;
    reason?: string;
  }[];
}

export { readBoardJson } from "./taskBoardRead";

interface TaskPage {
  entries: BoardTask[];
  updated?: string;
  "omnigent.ai:cursor"?: string;
  "omnigent.ai:changedThrough"?: string;
}
export interface BoardData {
  partial?: boolean;
  sourceCaches?: Record<string, SourceCache>;
  sourceStates?: Record<string, string>;
  tasks: BoardTask[];
  sources: TaskSource[];
  changedThrough?: string;
}
export const taskIdentity = (task: BoardTask) =>
  JSON.stringify([task["omnigent.ai:source"], task.uid]);
export const taskSourceGeneration = (source: TaskSource) =>
  source.snapshot?.sourceGeneration ?? source.created ?? source.id;
export const groupIdentity = (task: BoardTask) =>
  JSON.stringify([task["omnigent.ai:source"], task["omnigent.ai:group"]?.id ?? ""]);
export const taskProgress = (task: BoardTask): TaskProgress => task.progress ?? "needs-action";
export const isOpenTask = (task: BoardTask) =>
  ["needs-action", "in-process"].includes(taskProgress(task));

async function readTasks(
  params: URLSearchParams,
  publish?: (tasks: BoardTask[]) => void,
): Promise<{ tasks: BoardTask[]; changedThrough?: string }> {
  const tasks: BoardTask[] = [];
  let cursor: string | undefined;
  let changedThrough: string | undefined;
  const seen = new Set<string>();
  do {
    const query = new URLSearchParams(params);
    if (cursor) query.set("cursor", cursor);
    // eslint-disable-next-line no-await-in-loop
    const page = await readBoardJson<TaskPage>(`/v1/me/tasks?${query}`);
    if (!cursor) changedThrough = page["omnigent.ai:changedThrough"] ?? page.updated;
    tasks.push(...page.entries);
    publish?.([...tasks]);
    cursor = page["omnigent.ai:cursor"];
    if (cursor && seen.has(cursor)) throw new Error("Repeated task cursor");
    if (cursor) seen.add(cursor);
  } while (cursor);
  return { tasks, changedThrough };
}

/** Keep refreshes atomic; initial reads can publish usable pages while the rest load. */
export async function readTaskBoard(
  previousData?: BoardData,
  now = Date.now(),
  publish?: (data: BoardData) => void,
): Promise<BoardData> {
  const previous = previousData?.partial ? undefined : previousData;
  const { sources } = await readBoardJson<{ sources: TaskSource[] }>("/v1/me/tasks/sources");
  if (sources.some((source) => source.snapshot && source.snapshot.phase !== "legacy")) {
    return readPinnedSources(sources, previous, now, previous ? undefined : publish);
  }
  const cutoff = new Date(now - 365 * 86_400_000).toISOString();
  const sourceIds = new Set(sources.map((source) => source.id));
  const oldSources = new Map(previous?.sources.map((source) => [source.id, source]));
  const recreated = new Set(
    sources
      .filter(
        (source) =>
          !oldSources.has(source.id) ||
          taskSourceGeneration(source) !== taskSourceGeneration(oldSources.get(source.id)!),
      )
      .map((source) => source.id),
  );
  const held = new Map(
    previous?.tasks
      .filter(
        (task) =>
          sourceIds.has(task["omnigent.ai:source"]) && !recreated.has(task["omnigent.ai:source"]),
      )
      .map((task) => [taskIdentity(task), task]),
  );
  const merge = (tasks: BoardTask[]) => {
    for (const task of tasks) {
      if (task["omnigent.ai:gone"]) held.delete(taskIdentity(task));
      else held.set(taskIdentity(task), task);
    }
  };
  let changedThrough = previous?.changedThrough;
  const fullSources: (string | undefined)[] = previous ? [] : [undefined];
  if (previous) {
    for (const source of sources) {
      const priorRevision = oldSources.get(source.id)?.last_write?.time;
      if (recreated.has(source.id) || !priorRevision || !source.last_write?.time) {
        fullSources.push(source.id);
        continue;
      }
      if (source.last_write.time === priorRevision) continue;
      // Committed source metadata cannot advance past an invisible feeder transaction.
      // eslint-disable-next-line no-await-in-loop
      const result = await readTasks(
        new URLSearchParams({
          source: source.id,
          changed_after: new Date(Date.parse(priorRevision) - 60_000).toISOString(),
        }),
      );
      merge(result.tasks);
      changedThrough = result.changedThrough ?? changedThrough;
    }
  }
  for (const source of fullSources) {
    const params = new URLSearchParams({ state: "open" });
    if (source) params.set("source", source);
    // eslint-disable-next-line no-await-in-loop
    const open = await readTasks(
      params,
      !previous && publish ? (tasks) => publish({ tasks, sources, partial: true }) : undefined,
    );
    params.set("state", "closed");
    params.set("closed_after", cutoff);
    // eslint-disable-next-line no-await-in-loop
    const closed = await readTasks(params);
    if (source)
      for (const [key, task] of held) if (task["omnigent.ai:source"] === source) held.delete(key);
    merge(open.tasks);
    merge(closed.tasks);
    changedThrough = open.changedThrough ?? changedThrough;
  }
  const rows = new Map(sources.map((source) => [source.id, source]));
  const tasks = [...held.values()].filter(
    (task) =>
      isOpenTask(task) ||
      (task.progressUpdated ?? task["omnigent.ai:closedSeen"] ?? task.updated ?? cutoff) >= cutoff,
  );
  for (const task of tasks) {
    const id = task["omnigent.ai:source"];
    if (!rows.has(id)) rows.set(id, { id, name: null, source: null });
  }
  return { tasks, sources: [...rows.values()], changedThrough };
}

export function useTaskBoardData(enabled = true) {
  const cadence = useBoardCadence();
  const client = useQueryClient();
  return useQuery({
    queryKey: ["taskBoard", "list"],
    enabled,
    queryFn: () =>
      readTaskBoard(client.getQueryData<BoardData>(["taskBoard", "list"]), Date.now(), (data) =>
        client.setQueryData(["taskBoard", "list"], data),
      ),
    refetchInterval: cadence,
    refetchOnWindowFocus: true,
    retry: false,
  });
}

export function safeSourceLink(href: string | undefined | null): string | undefined {
  if (
    !href ||
    [...href].some(
      (char) => char.trim() === "" || char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127,
    )
  )
    return undefined;
  try {
    const url = new URL(href);
    return ["https:", "http:"].includes(url.protocol) &&
      url.hostname &&
      !url.username &&
      !url.password
      ? url.href
      : undefined;
  } catch {
    return undefined;
  }
}
