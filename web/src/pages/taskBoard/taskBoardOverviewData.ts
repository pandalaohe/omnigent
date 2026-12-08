import { useQuery } from "@tanstack/react-query";
import { parseEvent } from "@/lib/sse";
import { readBoardJson, type BoardTask, type TaskProgress } from "./taskBoardData";
import type { BoardSchedule, BoardSession } from "./taskBoardNative";
import { useBoardCadence } from "./taskBoardPreferences";
import { DAY, HOUR } from "./taskBoardRouteData";
import { sessionReplyTier } from "./boardAttentionData";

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
  stale?: boolean;
  laterKind?: "planned" | "recurring" | "deferred";
  recurText?: string;
  scheduleId?: string;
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

export interface OverviewTimeline {
  pastFrom: string;
  now: string;
  futureTo: string;
  done24Total: number;
  started24Total: number;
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
}

export type WaitKindId = "card" | "reply" | "decide" | "stall";

export interface OverviewWaitItem {
  id: string;
  kind: WaitKindId;
  text: string;
  at?: number;
  stale?: boolean;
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
}

export function parseTimelineHash(hash: string): TimelineHashState {
  const clean = hash.startsWith("#") ? hash.slice(1) : hash;
  if (!clean) return { active: false, scope: null };
  const params = new URLSearchParams(clean);
  if (params.get("tab") !== "tl") return { active: false, scope: null };
  const rawScope = params.get("scope");
  if (!rawScope) return { active: true, scope: null };
  const scope = rawScope.startsWith("project:") ? rawScope.slice("project:".length) : rawScope;
  return { active: true, scope: scope || null };
}

export function formatTimelineHash(scope: string | null): string {
  if (!scope) return "#tab=tl";
  return `#tab=tl&scope=${encodeURIComponent(`project:${scope}`)}`;
}

function sessionPromptMessage(session: BoardSession): string | undefined {
  const pendingIds = new Set(session.pending_approval_ids ?? []);
  for (const raw of session.pending_elicitations ?? []) {
    const event = parseEvent("response.elicitation_request", raw);
    if (
      event?.type === "elicitation_request" &&
      (!pendingIds.size || pendingIds.has(event.elicitationId)) &&
      event.triage?.state !== "offered"
    ) {
      return event.message || undefined;
    }
  }
  return undefined;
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

  const cardItems: OverviewWaitItem[] = [];
  const replyItems: OverviewWaitItem[] = [];
  for (const session of activeSessions) {
    const hasCard =
      !session.parent_session_id &&
      ((session.pending_approval_ids?.length ?? 0) > 0 ||
        (session.pending_elicitations_count ?? 0) > 0);
    if (hasCard) {
      cardItems.push({
        id: `card:${session.id}`,
        kind: "card",
        text: sessionPromptMessage(session) || session.title || session.id,
        at: session.updated_at ? session.updated_at * 1000 : undefined,
        session,
      });
      continue;
    }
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

  // Exclude stalled tasks whose linked session is currently live.
  const filteredStalled = overview.waiting.stalled.filter(
    (task) => !task.workedSessions.some((sid) => liveSessionIds.has(sid)),
  );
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
  const waitCount = cardItems.length + replyItems.length + decideItems.length;

  // Merge active Omnigent scheduled tasks into timeline future12h / later.
  const futureTo = now + 12 * HOUR;
  const futureItems = [...overview.timeline.future12h.items];
  const laterItems = [...overview.timeline.later.items];
  let extraFuture = 0;
  let extraLater = 0;
  if (!overview.project) {
    for (const sch of schedules) {
      if (sch.state !== "active" || !sch.next_run_at) continue;
      const runAt = Date.parse(sch.next_run_at);
      if (!Number.isFinite(runAt) || runAt <= now) continue;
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
    ...overview.timeline,
    future12h: {
      count: overview.timeline.future12h.count + extraFuture,
      items: futureItems,
    },
    later: {
      count: overview.timeline.later.count + extraLater,
      items: laterItems,
    },
  };

  const activeProjects = overview.projects.filter((p) => p.now > 0);
  const quietProjects = overview.projects.filter(
    (p) => p.now === 0 && (p.open > 0 || p.done24 > 0),
  );

  return {
    overview,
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

  const cap = 4;
  const futureShown: TimelineFutureNode[] = timeline.future12h.items
    .slice(0, cap)
    .map((item, idx) => {
      const at = item.plannedAt ? Date.parse(item.plannedAt) : now;
      const xPct = clampPct(((at - now) / futureSpan) * 100);
      return {
        item,
        at,
        xPct,
        anchor: anchorClass(xPct),
        row: idx % 2,
      };
    });
  const futureMore = timeline.future12h.items.slice(cap);
  const futureMoreCount = Math.max(0, timeline.future12h.count - futureShown.length);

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

  const cap = 6;
  const futureShown: TimelineFutureNode[] = timeline.future12h.items
    .slice(0, cap)
    .map((item, idx) => {
      const at = item.plannedAt ? Date.parse(item.plannedAt) : now;
      const xPct = clampPct(((at - now) / futureSpan) * 100);
      return {
        item,
        at,
        xPct,
        anchor: anchorClass(xPct),
        row: idx % 3,
      };
    });
  const futureMore = timeline.future12h.items.slice(cap);
  const futureMoreCount = Math.max(0, timeline.future12h.count - futureShown.length);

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
export function useTaskBoardOverview(project?: string | null, enabled = true) {
  const cadence = useBoardCadence();
  return useQuery({
    queryKey: ["taskBoard", "overview", project ?? ""],
    enabled,
    queryFn: () => {
      const params = new URLSearchParams();
      if (project) params.set("project", project);
      const qs = params.toString();
      return readBoardJson<OverviewResponse>(`/v1/me/tasks/overview${qs ? `?${qs}` : ""}`);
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
