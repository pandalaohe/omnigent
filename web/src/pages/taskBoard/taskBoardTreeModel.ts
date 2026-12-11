import { isOpenTask, taskIdentity, taskProgress, type BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import { DAY, HOUR, taskRelations } from "./taskBoardRouteData";
import {
  FUTURE_PLANNED_WINDOW_MS,
  boardRouteState,
  routeActivityMoment,
  routeClosureMoment,
  routeLive,
  routeState,
  taskPlannedMoment,
} from "./taskBoardRouteModel";
import type { SeriesDoneSummary, TreeSeriesNode } from "./taskBoardTreeData";
import { MAX_DISPLAY_COLUMNS, clipDisplayWidth } from "./taskBoardWidth";

export const PROJECT_DOING_CAP = 4;
export const PROJECT_FUTURE_CAP = 3;
export const DONE_TOP = 10;
export const DONE_PAGE = 10;
export const DONE_RECENT_WINDOW_MS = 7 * DAY;
export const DONE_MONTH_WINDOW_MS = 30 * DAY;

/** Canonical project scope key matching server `project_key` derivation. */
export function taskScopeProjectKey(task: BoardTask): string {
  const project = task["omnigent.ai:project"]?.trim();
  if (project) return project;
  const source = task["omnigent.ai:source"]?.trim();
  if (!source || source === "native") return "";
  return `src:${source}`;
}

/** Stored series ID matching server `group_id` (preferring canonical server field). */
export function taskScopeGroupId(task: BoardTask): string {
  if (task["omnigent.ai:groupId"] !== undefined) {
    return task["omnigent.ai:groupId"];
  }
  const gid = task["omnigent.ai:group"]?.id ?? "";
  if (
    task["omnigent.ai:source"] === "native" &&
    gid &&
    gid === (task["omnigent.ai:project"]?.trim() ?? "")
  ) {
    return "";
  }
  return gid;
}

export type TreeRowClass = "wait" | "stop" | "run" | "doing" | "stall" | "todo" | "shelf" | "done";

export interface TreeTaskFilters {
  query?: string;
  host?: string;
  agent?: string;
  parent?: string;
  watchingOnly?: boolean;
  watchedRefs?: ReadonlySet<string>;
}

export interface ProjectSeriesBlock {
  id: string;
  name: string;
  doing: BoardTask[];
  doingTotal: number;
  doingMore: number;
  future: BoardTask[];
  futureTotal: number;
  futureMore: number;
  restCount: number;
  totalOpen: number;
  allDoing: BoardTask[];
  allFuture: BoardTask[];
}

export interface ProjectRightPaneModel {
  stopped: BoardTask[];
  activeSeries: ProjectSeriesBlock[];
  quietSeries: ProjectSeriesBlock[];
  shelved: BoardTask[];
  doingCount: number;
  futureCount: number;
  nowCount: number;
  restCount: number;
}

export interface SeriesRightPaneModel {
  stopped: BoardTask[];
  doingNow: BoardTask[];
  doingRest: BoardTask[];
  future: BoardTask[];
  shelved: BoardTask[];
  doingCount: number;
  futureCount: number;
  nowCount: number;
  restCount: number;
}

export interface SeriesDoneSplit {
  top: BoardTask[];
  earlierCount: number;
  earlierPages: number;
  earlierUsesInitialCursor: boolean;
  hasOlder: boolean;
}

/** Clip text to at most `maxColumns` display columns, using the board's shared width rule. */
export function clipDisplayColumns(text: string, maxColumns = MAX_DISPLAY_COLUMNS): string {
  const clean = text.trim();
  return clean ? clipDisplayWidth(clean, maxColumns) : "";
}

export type BoardAttentionMarkLookup = ReadonlyMap<
  string,
  { board_mark?: "shelved" | "closed" | null; board_mark_active?: boolean }
>;

export function activeTaskBoardMark(
  task: Pick<BoardTask, "omnigent.ai:source" | "uid">,
  attentionByRef?: BoardAttentionMarkLookup,
): "shelved" | "closed" | null {
  if (!attentionByRef) return null;
  const row = attentionByRef.get(`${task["omnigent.ai:source"]}/${task.uid}`);
  if (!row || !row.board_mark || row.board_mark_active === false) return null;
  return row.board_mark;
}

export function treeRowClass(
  task: BoardTask,
  now: number,
  sessionsById?: ReadonlyMap<string, BoardSession>,
  boardMark?: "shelved" | "closed" | null,
): TreeRowClass {
  if (!isOpenTask(task) || boardMark === "closed") return "done";
  const state = boardRouteState(task, now, sessionsById, boardMark);
  if (state === "shelved") return "shelf";
  if (state === "waiting") return "wait";
  if (state === "stopped") return "stop";
  if (state === "running") return "run";
  if (state === "stalled") return "stall";
  if (state === "idle" || state === "ready" || state === "failed") return "doing";
  return "todo";
}

/** Match the board's shared "now" rule for waiting, live, planned and recent tasks. */
export function isTreeTaskNow(
  task: BoardTask,
  now: number,
  sessionsById?: ReadonlyMap<string, BoardSession>,
  boardMark?: "shelved" | "closed" | null,
): boolean {
  if (
    !isOpenTask(task) ||
    task.keywords?.shelved ||
    boardMark === "shelved" ||
    boardMark === "closed"
  )
    return false;
  const state = routeState(task, sessionsById, now, boardMark);
  if (state === "user" || state === "running" || routeLive(task, sessionsById, now)) return true;
  const planned = taskPlannedMoment(task, now);
  if (planned !== undefined && planned <= now + FUTURE_PLANNED_WINDOW_MS) return true;
  const updatedMs = task.updated ? Date.parse(task.updated) : NaN;
  const activityMs = routeActivityMoment(task);
  const candidates = [updatedMs, activityMs ?? NaN].filter((v) => Number.isFinite(v));
  if (!candidates.length) return false;
  return now - Math.max(...candidates) <= 24 * HOUR;
}

const CLS_RANK: Record<TreeRowClass, number> = {
  wait: -1,
  stop: 0,
  run: 1,
  doing: 2,
  stall: 3,
  todo: 4,
  shelf: 5,
  done: 6,
};

export function compareByAttention(
  a: BoardTask,
  b: BoardTask,
  now: number,
  sessionsById?: ReadonlyMap<string, BoardSession>,
  attentionByRef?: BoardAttentionMarkLookup,
): number {
  const aMark = activeTaskBoardMark(a, attentionByRef);
  const bMark = activeTaskBoardMark(b, attentionByRef);
  const aNow = isTreeTaskNow(a, now, sessionsById, aMark) ? 1 : 0;
  const bNow = isTreeTaskNow(b, now, sessionsById, bMark) ? 1 : 0;
  if (bNow !== aNow) return bNow - aNow;
  const aRank = CLS_RANK[treeRowClass(a, now, sessionsById, aMark)];
  const bRank = CLS_RANK[treeRowClass(b, now, sessionsById, bMark)];
  if (aRank !== bRank) return aRank - bRank;
  const aAt = routeActivityMoment(a) ?? (a.updated ? Date.parse(a.updated) : 0);
  const bAt = routeActivityMoment(b) ?? (b.updated ? Date.parse(b.updated) : 0);
  if (bAt !== aAt) return bAt - aAt;
  return taskIdentity(a).localeCompare(taskIdentity(b));
}

function compareFuture(
  a: BoardTask,
  b: BoardTask,
  now: number,
  sessionsById?: ReadonlyMap<string, BoardSession>,
): number {
  const aPlan = taskPlannedMoment(a, now);
  const bPlan = taskPlannedMoment(b, now);
  if (aPlan !== undefined && bPlan !== undefined && aPlan !== bPlan) return aPlan - bPlan;
  if (aPlan !== undefined && bPlan === undefined) return -1;
  if (aPlan === undefined && bPlan !== undefined) return 1;
  return compareByAttention(a, b, now, sessionsById);
}

/** Extract host and agent metadata from a task's live sessions, work spans, or linked sessions. */
export function taskHostAndAgent(
  task: BoardTask,
  sessionsById: ReadonlyMap<string, BoardSession>,
): { hosts: Set<string>; agents: Set<string>; liveHost?: string; liveAgent?: string } {
  const hosts = new Set<string>();
  const agents = new Set<string>();
  let liveHost: string | undefined;
  let liveAgent: string | undefined;

  for (const span of task["omnigent.ai:workedBy"] ?? []) {
    const sess = sessionsById.get(span.session);
    const host = span.host || sess?.effective_host_id || sess?.host_id || undefined;
    const agent = span.agent || sess?.agent_id || undefined;
    if (host) hosts.add(host);
    if (agent) agents.add(agent.toLowerCase());
    if (!span.to) {
      if (host && !liveHost) liveHost = host;
      if (agent && !liveAgent) liveAgent = agent;
    }
  }

  for (const srcSess of task["omnigent.ai:sourceDisplay"]?.sessions ?? []) {
    const sess = srcSess.id ? sessionsById.get(srcSess.id) : undefined;
    const host = srcSess.host || sess?.effective_host_id || sess?.host_id || undefined;
    const agent = srcSess.agentId || sess?.agent_id || undefined;
    if (host) hosts.add(host);
    if (agent) agents.add(agent.toLowerCase());
    if (srcSess.status === "running") {
      if (host && !liveHost) liveHost = host;
      if (agent && !liveAgent) liveAgent = agent;
    }
  }

  return { hosts, agents, liveHost, liveAgent };
}

/** Build parent -> children map within a task list (cycle-safe) and top-level roots. */
export function buildHierarchyRows(tasks: BoardTask[]): {
  roots: BoardTask[];
  childrenByParentId: Map<string, BoardTask[]>;
  childIdsByParentId: Map<string, Set<string>>;
} {
  const byId = new Map(tasks.map((task) => [taskIdentity(task), task]));
  const parentOf = new Map<string, string>();
  const childrenByParentId = new Map<string, BoardTask[]>();
  const childIdsByParentId = new Map<string, Set<string>>();

  for (const edge of taskRelations(tasks)) {
    if (edge.kind !== "parent" || !edge.to) continue;
    const parentId = taskIdentity(edge.from);
    const childId = taskIdentity(edge.to);
    if (parentId === childId || !byId.has(parentId) || !byId.has(childId)) continue;
    if (parentOf.has(childId)) continue;
    // Prevent cycles by walking ancestors.
    let cursor: string | undefined = parentId;
    let cyclic = false;
    while (cursor) {
      if (cursor === childId) {
        cyclic = true;
        break;
      }
      cursor = parentOf.get(cursor);
    }
    if (cyclic) continue;
    parentOf.set(childId, parentId);
    const list = childrenByParentId.get(parentId) ?? [];
    list.push(edge.to);
    childrenByParentId.set(parentId, list);
    const set = childIdsByParentId.get(parentId) ?? new Set<string>();
    set.add(childId);
    childIdsByParentId.set(parentId, set);
  }

  const roots = tasks.filter((task) => !parentOf.has(taskIdentity(task)));
  return { roots, childrenByParentId, childIdsByParentId };
}

export function matchesTreeFilters(
  task: BoardTask,
  filters: TreeTaskFilters,
  childrenByParentId: ReadonlyMap<string, BoardTask[]>,
  sessionsById: ReadonlyMap<string, BoardSession>,
): boolean {
  if (filters.watchingOnly && filters.watchedRefs) {
    const ref = `${task["omnigent.ai:source"]}/${task.uid}`;
    if (!filters.watchedRefs.has(ref)) return false;
  }
  if (filters.parent) {
    const id = taskIdentity(task);
    if (id !== filters.parent) {
      const kids = childrenByParentId.get(filters.parent) ?? [];
      if (!kids.some((kid) => taskIdentity(kid) === id)) return false;
    }
  }
  if (filters.host || filters.agent) {
    const { hosts, agents } = taskHostAndAgent(task, sessionsById);
    if (filters.host && !hosts.has(filters.host)) return false;
    if (filters.agent && !agents.has(filters.agent.toLowerCase())) return false;
  }
  if (filters.query) {
    const q = filters.query.trim().toLowerCase();
    if (q) {
      const hay = `${task["omnigent.ai:key"] ?? ""} ${task.title ?? ""} ${task.uid}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
  }
  return true;
}

export function buildProjectRightPane(
  tasks: BoardTask[],
  seriesNames: ReadonlyMap<string, string>,
  now: number,
  sessionsById?: ReadonlyMap<string, BoardSession>,
  attentionByRef?: BoardAttentionMarkLookup,
): ProjectRightPaneModel {
  const isShelvedTask = (t: BoardTask) =>
    Boolean(t.keywords?.shelved) || activeTaskBoardMark(t, attentionByRef) === "shelved";
  const openTasks = tasks.filter(
    (t) => isOpenTask(t) && activeTaskBoardMark(t, attentionByRef) !== "closed",
  );
  const shelved = openTasks
    .filter(isShelvedTask)
    .sort((a, b) => compareByAttention(a, b, now, sessionsById, attentionByRef));
  const active = openTasks
    .filter((t) => !isShelvedTask(t))
    .sort((a, b) => compareByAttention(a, b, now, sessionsById, attentionByRef));

  const stopped = active.filter(
    (t) => treeRowClass(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)) === "stop",
  );
  const nonStopped = active.filter(
    (t) => treeRowClass(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)) !== "stop",
  );

  const doingCount = nonStopped.filter((t) => taskProgress(t) === "in-process").length;
  const futureCount = nonStopped.filter((t) => taskProgress(t) === "needs-action").length;
  const nowCount = active.filter((t) =>
    isTreeTaskNow(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)),
  ).length;
  const restCount = active.length - nowCount;

  const grouped = new Map<string, BoardTask[]>();
  for (const task of nonStopped) {
    const gid = task["omnigent.ai:group"]?.id ?? "";
    const list = grouped.get(gid) ?? [];
    list.push(task);
    grouped.set(gid, list);
  }

  const blocks: ProjectSeriesBlock[] = [];
  for (const [gid, groupTasks] of grouped.entries()) {
    const fallbackName =
      groupTasks.find((t) => t["omnigent.ai:group"]?.name)?.["omnigent.ai:group"]?.name ?? "";
    const name = seriesNames.get(gid) || fallbackName || gid;
    const allDoing = groupTasks
      .filter((t) => taskProgress(t) === "in-process")
      .sort((a, b) => compareByAttention(a, b, now, sessionsById, attentionByRef));
    const allFuture = groupTasks
      .filter((t) => taskProgress(t) === "needs-action")
      .sort((a, b) => compareFuture(a, b, now, sessionsById));
    const nowDoing = allDoing.filter((t) =>
      isTreeTaskNow(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)),
    );
    const nowFuture = allFuture.filter((t) =>
      isTreeTaskNow(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)),
    );
    const restInSeries = groupTasks.length - nowDoing.length - nowFuture.length;
    blocks.push({
      id: gid,
      name,
      doing: nowDoing.slice(0, PROJECT_DOING_CAP),
      doingTotal: nowDoing.length,
      doingMore: Math.max(0, nowDoing.length - PROJECT_DOING_CAP),
      future: nowFuture.slice(0, PROJECT_FUTURE_CAP),
      futureTotal: nowFuture.length,
      futureMore: Math.max(0, nowFuture.length - PROJECT_FUTURE_CAP),
      restCount: restInSeries,
      totalOpen: groupTasks.length,
      allDoing,
      allFuture,
    });
  }

  const activeSeries = blocks
    .filter((b) => b.doingTotal > 0 || b.futureTotal > 0)
    .sort(
      (a, b) =>
        b.doingTotal + b.futureTotal - (a.doingTotal + a.futureTotal) ||
        b.totalOpen - a.totalOpen ||
        a.name.localeCompare(b.name),
    );
  const quietSeries = blocks
    .filter((b) => b.doingTotal === 0 && b.futureTotal === 0)
    .sort((a, b) => b.totalOpen - a.totalOpen || a.name.localeCompare(b.name));

  return {
    stopped,
    activeSeries,
    quietSeries,
    shelved,
    doingCount,
    futureCount,
    nowCount,
    restCount,
  };
}

export function buildSeriesRightPane(
  openTasks: BoardTask[],
  now: number,
  sessionsById?: ReadonlyMap<string, BoardSession>,
  attentionByRef?: BoardAttentionMarkLookup,
): SeriesRightPaneModel {
  const isShelvedTask = (t: BoardTask) =>
    Boolean(t.keywords?.shelved) || activeTaskBoardMark(t, attentionByRef) === "shelved";
  const open = openTasks.filter(
    (t) => isOpenTask(t) && activeTaskBoardMark(t, attentionByRef) !== "closed",
  );
  const shelved = open
    .filter(isShelvedTask)
    .sort((a, b) => compareByAttention(a, b, now, sessionsById, attentionByRef));
  const active = open
    .filter((t) => !isShelvedTask(t))
    .sort((a, b) => compareByAttention(a, b, now, sessionsById, attentionByRef));

  const stopped = active.filter(
    (t) => treeRowClass(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)) === "stop",
  );
  const doing = active
    .filter(
      (t) =>
        taskProgress(t) === "in-process" &&
        treeRowClass(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)) !== "stop",
    )
    .sort((a, b) => compareByAttention(a, b, now, sessionsById, attentionByRef));
  const future = active
    .filter(
      (t) =>
        taskProgress(t) === "needs-action" &&
        treeRowClass(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)) !== "stop",
    )
    .sort((a, b) => compareFuture(a, b, now, sessionsById));

  const doingNow = doing.filter((t) =>
    isTreeTaskNow(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)),
  );
  const doingRest = doing.filter(
    (t) => !isTreeTaskNow(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)),
  );
  const nowCount = active.filter((t) =>
    isTreeTaskNow(t, now, sessionsById, activeTaskBoardMark(t, attentionByRef)),
  ).length;
  const restCount = active.length - nowCount;

  return {
    stopped,
    doingNow,
    doingRest,
    future,
    shelved,
    doingCount: doing.length,
    futureCount: future.length,
    nowCount,
    restCount,
  };
}

export function splitSeriesDone(
  initialEntries: BoardTask[],
  seriesDone: SeriesDoneSummary | null,
  now: number,
): SeriesDoneSplit {
  const weekCutoff = now - DONE_RECENT_WINDOW_MS;
  const top = initialEntries
    .filter((task) => {
      const closedAt = routeClosureMoment(task);
      return closedAt !== undefined && closedAt >= weekCutoff;
    })
    .slice(0, DONE_TOP);
  const within30d = seriesDone ? seriesDone.within30d : initialEntries.length;
  const earlierCount = Math.max(0, within30d - top.length);
  const earlierPages = earlierCount > 0 ? Math.ceil(earlierCount / DONE_PAGE) : 0;
  return {
    top,
    earlierCount,
    earlierPages,
    earlierUsesInitialCursor: top.length >= DONE_TOP,
    hasOlder: Boolean(seriesDone?.hasOlder),
  };
}

export function partitionTreeSeries(
  series: TreeSeriesNode[],
  nowComputed: boolean,
): {
  active: TreeSeriesNode[];
  rest: TreeSeriesNode[];
  shelvedOnly: TreeSeriesNode[];
} {
  if (!nowComputed) {
    return {
      active: series.filter((s) => s.open > 0),
      rest: [],
      shelvedOnly: [],
    };
  }
  const active: TreeSeriesNode[] = [];
  const rest: TreeSeriesNode[] = [];
  const shelvedOnly: TreeSeriesNode[] = [];
  for (const item of series) {
    const activeOpen = item.activeOpen ?? item.open;
    const shelved = item.shelved ?? 0;
    if (activeOpen <= 0 && shelved > 0) {
      shelvedOnly.push(item);
    } else if ((item.now ?? 0) > 0 || (item.stopped ?? item.wait ?? 0) > 0) {
      active.push(item);
    } else if (activeOpen > 0) {
      rest.push(item);
    }
  }
  return { active, rest, shelvedOnly };
}
