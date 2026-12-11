import { useQuery } from "@tanstack/react-query";
import type { BoardTask, TaskProgress } from "./taskBoardData";
import { readBoardJson, useBoardReadScope } from "./taskBoardRead";
import type { BoardSchedule, BoardSession } from "./taskBoardNative";
import { useBoardCadence } from "./taskBoardPreferences";
import type { BoardDocFile, DocKind } from "./taskBoardDocumentsData";
import { DAY, HOUR } from "./taskBoardRouteData";
import { collectActionableSessionPrompts, sessionReplyTier } from "./boardAttentionData";

export type OverviewTaskState = "waiting" | "running" | "doing" | "stalled" | "todo" | "shelved";

export interface OverviewTaskItem {
  source: string;
  uid: string;
  projectKey: string;
  groupId: string;
  key: string | null;
  title: string;
  progress: TaskProgress;
  state: OverviewTaskState;
  scheduled: boolean;
  plannedAt: string | null;
  liveSessions: string[];
  workedSessions: string[];
  lastActivity?: string;
  startedAt?: string;
  waitingNote?: string;
  at?: string;
  updated?: string | null;
  sequence?: number;
  stale?: boolean;
  laterKind?: "planned" | "recurring" | "deferred";
  recurText?: string;
  scheduleId?: string;
  inNow?: boolean;
}

export interface OverviewClosedItem {
  source: string;
  uid: string;
  projectKey: string;
  groupId: string;
  key: string | null;
  title: string;
  progress: TaskProgress;
  closedAt: string;
}

export interface OverviewTimelineBucket<T = OverviewClosedItem | OverviewTaskItem> {
  index: number;
  from: string;
  to: string;
  count: number;
  items: T[];
}

export interface OverviewTimelineList<T = OverviewTaskItem> {
  count: number;
  items: T[];
}

export interface OverviewClosedScope {
  projectKey: string;
  groupId: string;
  name: string | null;
}

export interface OverviewTimeline {
  pastFrom: string;
  now: string;
  futureTo: string;
  done24Total: number;
  started24Total: number;
  closedScopes?: OverviewClosedScope[];
  done6h: OverviewTimelineBucket<OverviewClosedItem>[];
  done2h: OverviewTimelineBucket<OverviewClosedItem>[];
  started6h: OverviewTimelineBucket<OverviewTaskItem>[];
  started3h: OverviewTimelineBucket<OverviewTaskItem>[];
  earlier: OverviewTimelineList<OverviewTaskItem>;
  future12h: OverviewTimelineList<OverviewTaskItem>;
  later: OverviewTimelineList<OverviewTaskItem>;
  unplannedTodo: OverviewTimelineList<OverviewTaskItem>;
  sourcesWithoutPlanned: string[];
}

export interface OverviewProjectStats {
  key: string;
  name: string | null;
  now: number;
  wait: number;
  run: number;
  rest: number;
  open: number;
  shelved: number;
  done24: number;
  stalled: number;
}

export interface OverviewSessionCounts {
  stopped: number;
  failed: number;
  moving: { running: number; background: number; timer: number; stuck: number };
  by_project: { project: string | null; stopped: number; moving: number }[];
}

export interface DocsTodaySummary {
  n: number;
  by_kind: Record<DocKind, number>;
  rows: BoardDocFile[];
}

export interface OverviewResponse {
  asOf: string;
  project: string | null;
  tiles: {
    done24: number;
    done24Projects: number;
    now: number;
    otherOpen: number;
    shelved: number;
    stalled: number;
    waitingTasks: number;
    runningTasks: number;
  };
  waiting: {
    decide: OverviewTaskItem[];
    stalled: OverviewTaskItem[];
  };
  now: {
    total: number;
    items: OverviewTaskItem[];
  };
  timeline: OverviewTimeline;
  projects: OverviewProjectStats[];
  sessions?: OverviewSessionCounts;
  docs_today?: DocsTodaySummary;
}

export type WaitKindId = "card" | "reply" | "decide" | "stall";

export interface OverviewWaitItem {
  id: string;
  kind: WaitKindId;
  text: string;
  at?: number;
  stale?: boolean;
  placeholder?: boolean;
  task?: OverviewTaskItem;
  session?: BoardSession;
}

export interface OverviewWaitKindGroup {
  id: WaitKindId;
  soft?: boolean;
  items: OverviewWaitItem[];
}

export interface MergedOverview {
  overview: OverviewResponse;
  liveSessionCount: number;
  runningSessionCount: number;
  waitKinds: OverviewWaitKindGroup[];
  waitCount: number;
  stalledCount: number;
  timeline: OverviewTimeline;
  activeProjects: OverviewProjectStats[];
  quietProjects: OverviewProjectStats[];
}

export interface TimelineHashState {
  active: boolean;
  scope: string | null;
  series?: string | null;
}

export function parseTimelineHash(hash: string): TimelineHashState {
  const clean = hash.startsWith("#") ? hash.slice(1) : hash;
  if (!clean) return { active: false, scope: null };
  const params = new URLSearchParams(clean);
  if (params.get("tab") !== "tl") return { active: false, scope: null };
  const rawScope = params.get("scope");
  if (!rawScope) return { active: true, scope: null };
  const scope = rawScope.startsWith("project:") ? rawScope.slice("project:".length) : rawScope;
  return {
    active: true,
    scope: scope || null,
    ...(scope && params.has("series") ? { series: params.get("series") } : {}),
  };
}

export function formatTimelineHash(scope: string | null, series?: string | null): string {
  if (!scope) return "#tab=tl";
  const group = series == null ? "" : `&series=${encodeURIComponent(series)}`;
  return `#tab=tl&scope=${encodeURIComponent(`project:${scope}`)}${group}`;
}

export function mergeOverviewWithSessions(
  overview: OverviewResponse,
  sessions: BoardSession[],
  schedules: BoardSchedule[],
  now = Date.now(),
): MergedOverview {
  const activeSessions = sessions.filter((s) => !s.archived && s.status !== "archived");
  const liveSessionIds = new Set(
    activeSessions
      .filter((s) => s.status === "running" || s.status === "idle" || s.status === "waiting")
      .map((s) => s.id),
  );
  const runningSessionCount = activeSessions.filter((s) => s.status === "running").length;

  // Reuse Attention's exact prompt deduplication, offered-triage exclusion, origin checks,
  // and placeholder counting so Overview counts actionable questions (not raw session counts).
  const actionablePrompts = collectActionableSessionPrompts(activeSessions);
  const promptSessionIds = new Set(actionablePrompts.map((prompt) => prompt.session.id));
  const cardItems: OverviewWaitItem[] = actionablePrompts.map((prompt) => ({
    id: `card:${prompt.id}`,
    kind: "card",
    text: prompt.text,
    at: prompt.session.updated_at ? prompt.session.updated_at * 1000 : undefined,
    placeholder: prompt.placeholder,
    session: prompt.session,
  }));
  const replyItems: OverviewWaitItem[] = [];
  for (const session of activeSessions) {
    if (promptSessionIds.has(session.id)) continue;
    if (sessionReplyTier(session) === "needsReply") {
      replyItems.push({
        id: `reply:${session.id}`,
        kind: "reply",
        text: session.need || session.last_message_preview || session.title || session.id,
        at: session.updated_at ? session.updated_at * 1000 : undefined,
        session,
      });
    }
  }

  const decideItems: OverviewWaitItem[] = overview.waiting.decide.map((task) => ({
    id: `decide:${task.source}:${task.uid}`,
    kind: "decide",
    text: task.waitingNote || task.title,
    at: task.at ? Date.parse(task.at) : undefined,
    stale: task.stale,
    task,
  }));

  // Reconcile stalled tasks whose linked session is currently live across ALL projections
  // (waiting.stalled, tiles, now.items, projects, and timeline).
  const revivedTaskKeys = new Set<string>();
  const revivedTasks: OverviewTaskItem[] = [];
  const filteredStalled: OverviewTaskItem[] = [];
  for (const task of overview.waiting.stalled) {
    if (task.workedSessions.some((sid) => liveSessionIds.has(sid))) {
      revivedTaskKeys.add(`${task.source}:${task.uid}`);
      revivedTasks.push(task);
    } else {
      filteredStalled.push(task);
    }
  }

  const promoteIfRevived = (task: OverviewTaskItem): OverviewTaskItem => {
    const key = `${task.source}:${task.uid}`;
    if (!revivedTaskKeys.has(key)) return task;
    const live = task.workedSessions.filter((sid) => liveSessionIds.has(sid));
    return {
      ...task,
      state: "running",
      liveSessions: live.length ? live : task.liveSessions,
    };
  };

  let reconciledOverview = overview;
  if (revivedTasks.length > 0) {
    const nowKeySet = new Set(overview.now.items.map((t) => `${t.source}:${t.uid}`));
    const nowCap =
      overview.now.total > overview.now.items.length ? overview.now.items.length : null;
    let newlyNowCount = 0;
    const newlyNowByProject = new Map<string, number>();
    const revivedByProject = new Map<string, number>();
    for (const task of revivedTasks) {
      revivedByProject.set(task.projectKey, (revivedByProject.get(task.projectKey) ?? 0) + 1);
      const key = `${task.source}:${task.uid}`;
      const alreadyInNow = task.inNow ?? nowKeySet.has(key);
      if (!alreadyInNow) {
        newlyNowCount += 1;
        newlyNowByProject.set(task.projectKey, (newlyNowByProject.get(task.projectKey) ?? 0) + 1);
      }
    }
    const mergedNowItems = [
      ...overview.now.items.map(promoteIfRevived),
      ...revivedTasks.filter((t) => !nowKeySet.has(`${t.source}:${t.uid}`)).map(promoteIfRevived),
    ];
    const nextNowItems = nowCap !== null ? mergedNowItems.slice(0, nowCap) : mergedNowItems;
    const nextProjects = overview.projects.map((proj) => {
      const revived = revivedByProject.get(proj.key) ?? 0;
      if (!revived) return proj;
      const addedNow = newlyNowByProject.get(proj.key) ?? 0;
      return {
        ...proj,
        stalled: Math.max(0, proj.stalled - revived),
        run: proj.run + revived,
        now: proj.now + addedNow,
        rest: Math.max(0, proj.rest - addedNow),
      };
    });
    reconciledOverview = {
      ...overview,
      tiles: {
        ...overview.tiles,
        stalled: Math.max(0, overview.tiles.stalled - revivedTasks.length),
        runningTasks: overview.tiles.runningTasks + revivedTasks.length,
        now: overview.tiles.now + newlyNowCount,
        otherOpen: Math.max(0, overview.tiles.otherOpen - newlyNowCount),
      },
      waiting: {
        ...overview.waiting,
        stalled: filteredStalled,
      },
      now: {
        total: overview.now.total + newlyNowCount,
        items: nextNowItems,
      },
      timeline: {
        ...overview.timeline,
        earlier: {
          ...overview.timeline.earlier,
          items: overview.timeline.earlier.items.map(promoteIfRevived),
        },
        future12h: {
          ...overview.timeline.future12h,
          items: overview.timeline.future12h.items.map(promoteIfRevived),
        },
        later: {
          ...overview.timeline.later,
          items: overview.timeline.later.items.map(promoteIfRevived),
        },
      },
      projects: nextProjects,
    };
  }

  const stallItems: OverviewWaitItem[] = filteredStalled.map((task) => ({
    id: `stall:${task.source}:${task.uid}`,
    kind: "stall",
    text: task.title,
    at: task.at ? Date.parse(task.at) : undefined,
    task,
  }));

  const waitKinds: OverviewWaitKindGroup[] = [
    { id: "card", items: cardItems },
    { id: "reply", items: replyItems },
    { id: "decide", items: decideItems },
    { id: "stall", soft: true, items: stallItems },
  ];
  const countedCards = cardItems.filter((item) => !item.placeholder).length;
  const decideTotal = Math.max(reconciledOverview.tiles.waitingTasks, decideItems.length);
  const waitCount = countedCards + replyItems.length + decideTotal;

  // Merge active Omnigent scheduled tasks into timeline future12h / later using the API's
  // exact now and futureTo boundaries so tasks and schedules align on the same 12h window.
  const apiNow =
    Date.parse(reconciledOverview.timeline.now) || Date.parse(reconciledOverview.asOf) || now;
  const futureTo = Date.parse(reconciledOverview.timeline.futureTo) || apiNow + 12 * HOUR;
  const futureItems = [...reconciledOverview.timeline.future12h.items];
  const laterItems = [...reconciledOverview.timeline.later.items];
  let extraFuture = 0;
  let extraLater = 0;
  if (!reconciledOverview.project) {
    for (const sch of schedules) {
      if (sch.state !== "active" || !sch.next_run_at) continue;
      const runAt = Date.parse(sch.next_run_at);
      if (!Number.isFinite(runAt) || runAt <= apiNow) continue;
      const synthetic: OverviewTaskItem = {
        source: "schedule",
        uid: `schedule:${sch.id}`,
        projectKey: "",
        groupId: "",
        key: null,
        title: sch.name,
        progress: "needs-action",
        state: "todo",
        scheduled: true,
        plannedAt: new Date(runAt).toISOString(),
        liveSessions: [],
        workedSessions: [],
        scheduleId: sch.id,
        ...(runAt > futureTo ? { laterKind: "planned" as const } : {}),
      };
      if (runAt <= futureTo) {
        futureItems.push(synthetic);
        extraFuture++;
      } else {
        laterItems.push(synthetic);
        extraLater++;
      }
    }
  }
  futureItems.sort((a, b) => Date.parse(a.plannedAt ?? "") - Date.parse(b.plannedAt ?? ""));
  laterItems.sort((a, b) => {
    const ta = a.plannedAt ? Date.parse(a.plannedAt) : Infinity;
    const tb = b.plannedAt ? Date.parse(b.plannedAt) : Infinity;
    return ta - tb;
  });

  const timeline: OverviewTimeline = {
    ...reconciledOverview.timeline,
    future12h: {
      count: reconciledOverview.timeline.future12h.count + extraFuture,
      items: futureItems,
    },
    later: {
      count: reconciledOverview.timeline.later.count + extraLater,
      items: laterItems,
    },
  };

  const activeProjects = reconciledOverview.projects.filter((p) => p.now > 0);
  const quietProjects = reconciledOverview.projects.filter(
    (p) => p.now === 0 && (p.open > 0 || p.done24 > 0),
  );

  return {
    overview: reconciledOverview,
    liveSessionCount: activeSessions.length,
    runningSessionCount,
    waitKinds,
    waitCount,
    stalledCount: stallItems.length,
    timeline,
    activeProjects,
    quietProjects,
  };
}

export interface NarrowPastNode {
  index: number;
  from: number;
  to: number;
  xPct: number;
  anchor: "" | "al" | "ar";
  row: 0 | 1;
  doneCount: number;
  startedCount: number;
  doneItems: OverviewClosedItem[];
  startedItems: OverviewTaskItem[];
}

export interface TimelineFutureNode {
  item: OverviewTaskItem;
  items: OverviewTaskItem[];
  at: number;
  xPct: number;
  anchor: "" | "al" | "ar";
  row: number;
}

export interface NarrowTimelineModel {
  pastFrom: number;
  now: number;
  futureTo: number;
  pastNodes: NarrowPastNode[];
  futureShown: TimelineFutureNode[];
  futureMore: OverviewTaskItem[];
  futureMoreCount: number;
  laterShown: OverviewTaskItem[];
  laterMoreCount: number;
}

export interface WidePastBucketNode<T> {
  index: number;
  from: number;
  to: number;
  xPct: number;
  anchor: "" | "al" | "ar";
  row: 0 | 1;
  count: number;
  items: T[];
}

export interface WideTimelineModel {
  pastFrom: number;
  now: number;
  futureTo: number;
  doneNodes: WidePastBucketNode<OverviewClosedItem>[];
  startedNodes: WidePastBucketNode<OverviewTaskItem>[];
  futureShown: TimelineFutureNode[];
  futureMore: OverviewTaskItem[];
  futureMoreCount: number;
  laterShown: OverviewTaskItem[];
  laterMoreCount: number;
}

function clampPct(value: number, min = 4, max = 96): number {
  return Math.max(min, Math.min(max, value));
}

function anchorClass(xPct: number): "" | "al" | "ar" {
  return xPct < 18 ? "al" : xPct > 82 ? "ar" : "";
}

function buildFutureNodes(
  allItems: OverviewTaskItem[],
  totalCount: number,
  now: number,
  futureSpan: number,
  cap: number,
  maxRows: number,
  minGapPct: number,
): { shown: TimelineFutureNode[]; more: OverviewTaskItem[]; moreCount: number } {
  const placed: { items: OverviewTaskItem[]; at: number; xPct: number; row: number }[] = [];
  const rowLastX = Array.from({ length: maxRows }, () => -Infinity);
  const overflow: OverviewTaskItem[] = [];

  for (const item of allItems) {
    const at = item.plannedAt ? Date.parse(item.plannedAt) : now;
    const xPct = clampPct(((at - now) / futureSpan) * 100);
    const prev = placed[placed.length - 1];
    if (prev && Math.abs(xPct - prev.xPct) < 2) {
      prev.items.push(item);
      continue;
    }
    const freeRow = rowLastX.findIndex((lastX) => xPct - lastX >= minGapPct);
    if (freeRow !== -1) {
      if (placed.length < cap) {
        placed.push({ items: [item], at, xPct, row: freeRow });
        rowLastX[freeRow] = xPct;
      } else {
        overflow.push(item);
      }
      continue;
    }
    let nearestIdx = -1;
    let nearestDist = Infinity;
    for (let i = 0; i < placed.length; i++) {
      const dist = Math.abs(xPct - placed[i]!.xPct);
      if (dist < nearestDist) {
        nearestDist = dist;
        nearestIdx = i;
      }
    }
    if (nearestIdx !== -1 && nearestDist < minGapPct) {
      placed[nearestIdx]!.items.push(item);
    } else {
      overflow.push(item);
    }
  }

  const shown: TimelineFutureNode[] = placed.map((cluster) => ({
    item: cluster.items[0]!,
    items: cluster.items,
    at: cluster.at,
    xPct: cluster.xPct,
    anchor: anchorClass(cluster.xPct),
    row: cluster.row,
  }));
  const shownItemCount = shown.reduce((sum, node) => sum + node.items.length, 0);
  const moreCount = Math.max(0, totalCount - shownItemCount);
  return { shown, more: overflow, moreCount };
}

export function buildNarrowTimelineModel(
  timeline: OverviewTimeline,
  fallbackNow = Date.now(),
): NarrowTimelineModel {
  const now = Date.parse(timeline.now) || fallbackNow;
  const pastFrom = Date.parse(timeline.pastFrom) || now - DAY;
  const futureTo = Date.parse(timeline.futureTo) || now + 12 * HOUR;
  const pastSpan = Math.max(1, now - pastFrom);
  const futureSpan = Math.max(1, futureTo - now);

  const pastNodes: NarrowPastNode[] = [];
  for (let i = 0; i < 4; i++) {
    const doneBucket = timeline.done6h[i];
    const startBucket = timeline.started6h[i];
    const doneCount = doneBucket?.count ?? 0;
    const startedCount = startBucket?.count ?? 0;
    if (doneCount === 0 && startedCount === 0) continue;
    const from = pastFrom + i * 6 * HOUR;
    const to = from + 6 * HOUR;
    const mid = from + 3 * HOUR;
    const xPct = clampPct(((mid - pastFrom) / pastSpan) * 100);
    pastNodes.push({
      index: i,
      from,
      to,
      xPct,
      anchor: anchorClass(xPct),
      row: (i % 2) as 0 | 1,
      doneCount,
      startedCount,
      doneItems: doneBucket?.items ?? [],
      startedItems: startBucket?.items ?? [],
    });
  }

  const {
    shown: futureShown,
    more: futureMore,
    moreCount: futureMoreCount,
  } = buildFutureNodes(
    timeline.future12h.items,
    timeline.future12h.count,
    now,
    futureSpan,
    4,
    2,
    56,
  );

  const laterShown = timeline.later.items.slice(0, 4);
  const laterMoreCount = Math.max(0, timeline.later.count - laterShown.length);

  return {
    pastFrom,
    now,
    futureTo,
    pastNodes,
    futureShown,
    futureMore,
    futureMoreCount,
    laterShown,
    laterMoreCount,
  };
}

export function buildWideTimelineModel(
  timeline: OverviewTimeline,
  fallbackNow = Date.now(),
): WideTimelineModel {
  const now = Date.parse(timeline.now) || fallbackNow;
  const pastFrom = Date.parse(timeline.pastFrom) || now - DAY;
  const futureTo = Date.parse(timeline.futureTo) || now + 12 * HOUR;
  const pastSpan = Math.max(1, now - pastFrom);
  const futureSpan = Math.max(1, futureTo - now);

  const doneNodes: WidePastBucketNode<OverviewClosedItem>[] = [];
  for (const bucket of timeline.done2h) {
    if (bucket.count <= 0) continue;
    const from = pastFrom + bucket.index * 2 * HOUR;
    const to = from + 2 * HOUR;
    const xPct = clampPct(((from + HOUR - pastFrom) / pastSpan) * 100);
    doneNodes.push({
      index: bucket.index,
      from,
      to,
      xPct,
      anchor: anchorClass(xPct),
      row: (bucket.index % 2) as 0 | 1,
      count: bucket.count,
      items: bucket.items,
    });
  }

  const startedNodes: WidePastBucketNode<OverviewTaskItem>[] = [];
  for (const bucket of timeline.started3h) {
    if (bucket.count <= 0) continue;
    const from = pastFrom + bucket.index * 3 * HOUR;
    const to = from + 3 * HOUR;
    const xPct = clampPct(((from + 1.5 * HOUR - pastFrom) / pastSpan) * 100);
    startedNodes.push({
      index: bucket.index,
      from,
      to,
      xPct,
      anchor: anchorClass(xPct),
      row: (bucket.index % 2) as 0 | 1,
      count: bucket.count,
      items: bucket.items,
    });
  }

  const {
    shown: futureShown,
    more: futureMore,
    moreCount: futureMoreCount,
  } = buildFutureNodes(
    timeline.future12h.items,
    timeline.future12h.count,
    now,
    futureSpan,
    6,
    3,
    34,
  );

  const laterShown = timeline.later.items.slice(0, 12);
  const laterMoreCount = Math.max(0, timeline.later.count - laterShown.length);

  return {
    pastFrom,
    now,
    futureTo,
    doneNodes,
    startedNodes,
    futureShown,
    futureMore,
    futureMoreCount,
    laterShown,
    laterMoreCount,
  };
}

/** Fixed-schedule poll of GET /v1/me/tasks/overview (no WS re-list invalidations). */
export function boardOverviewKey(scope: string, project?: string | null, series?: string | null) {
  return ["taskBoard", "overview", scope, project ?? "", series ?? null] as const;
}

export function useTaskBoardOverview(
  project?: string | null,
  enabled = true,
  series?: string | null,
) {
  const cadence = useBoardCadence();
  const scope = useBoardReadScope();
  return useQuery({
    queryKey: boardOverviewKey(scope, project, series),
    enabled,
    queryFn: ({ signal }) => {
      const params = new URLSearchParams();
      if (project) params.set("project", project);
      if (project && series != null) params.set("group", series);
      if (!project) {
        const now = new Date();
        params.set(
          "since",
          new Date(now.getFullYear(), now.getMonth(), now.getDate()).toISOString(),
        );
      }
      const qs = params.toString();
      return readBoardJson<OverviewResponse>(`/v1/me/tasks/overview${qs ? `?${qs}` : ""}`, signal);
    },
    refetchInterval: () => {
      const configured = cadence();
      return configured === false ? false : Math.max(configured, 60_000);
    },
    refetchOnWindowFocus: false,
    retry: false,
  });
}

/** Primary-key item fetch when opening a single task card from Overview or Timeline. */
export function useTaskBoardItem(source: string | null, uid: string | null, enabled = true) {
  return useQuery({
    queryKey: ["taskBoard", "item", source ?? "", uid ?? ""],
    enabled: enabled && Boolean(source && uid),
    queryFn: () => {
      const params = new URLSearchParams({ source: source!, uid: uid! });
      return readBoardJson<BoardTask>(`/v1/me/tasks/item?${params}`);
    },
    staleTime: 30_000,
    retry: false,
  });
}
