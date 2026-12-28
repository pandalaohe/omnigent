import { parseEvent } from "@/lib/sse";
import { isOpenTask, readBoardJson, taskIdentity, type BoardTask } from "./taskBoardData";
import { t } from "./taskBoardText";
import { mergeDisplaySession, sessionObservation, type DisplaySession } from "./taskBoardDisplay";
import { isBlindRawPrompt, sessionHostId, sessionTree, type BoardSession } from "./taskBoardNative";
import type { SourceCache } from "./taskBoardSnapshotData";
import { boardColors } from "./taskBoardVisual";
import { MAX_DISPLAY_COLUMNS, clipDisplayWidth } from "./taskBoardWidth";
import { isMovingState, visibleStoppedSession, sessionActivityState } from "./taskBoardLiveness";

export type SessionScope = "move" | "stop" | "all" | "archived";
type LegacySessionScope = "run" | "alive" | "me";
export type SessionSort = "recent" | "me" | "proj" | "longest";

export interface SessionWaitingState {
  needsMe: boolean;
  kind?: "card" | "reply";
  offeredToParent: boolean;
  elicitationId?: string;
  questions: { id: string; text: string }[];
}

export interface SessionPlanSummary {
  done: number;
  total: number;
  percent: number;
  currentLabel?: string;
}

export interface SessionFamily {
  root: SessionRow;
  contextOnly?: boolean;
  children: { row: SessionRow; depth: number }[];
}

export type SessionBoundTask = BoardTask & {
  "omnigent.ai:sessionWork"?: { firstAt?: string; lastAt?: string };
};

export interface SessionBoundTasksPage {
  session: string;
  entries: SessionBoundTask[];
  cursor?: string | null;
}

type ParsedElicitationEvent = Extract<
  NonNullable<ReturnType<typeof parseEvent>>,
  { type: "elicitation_request" }
>;

function parseOfferedRawEvents(rawList?: Record<string, unknown>[]): Record<string, unknown>[] {
  if (!rawList?.length) return [];
  return rawList.filter((raw) => {
    const parsed = parseEvent("response.elicitation_request", raw);
    return (
      parsed?.type === "elicitation_request" &&
      parsed.triage?.state === "offered" &&
      !isBlindRawPrompt(raw)
    );
  });
}

/** The session stream and prompt snapshots own liveness and indexed approvals; carry offered-only events from detail. */
export function mergeBoardSessionDetail(list: BoardSession, detail?: BoardSession): BoardSession {
  if (!detail || (detail.updated_at ?? 0) < (list.updated_at ?? 0)) return list;
  const listEvents = list.pending_elicitations;
  const actionableIds = new Set(list.pending_approval_ids ?? []);
  const detailOffered = parseOfferedRawEvents(detail.pending_elicitations);
  let pendingElicitations = listEvents;
  if (detailOffered.length > 0) {
    const existingIds = new Set(
      (listEvents ?? [])
        .map((raw) => parseEvent("response.elicitation_request", raw))
        .filter((e): e is ParsedElicitationEvent => e?.type === "elicitation_request")
        .map((e) => e.elicitationId),
    );
    const additions = detailOffered.filter((raw) => {
      const parsed = parseEvent("response.elicitation_request", raw);
      return (
        parsed?.type === "elicitation_request" &&
        !existingIds.has(parsed.elicitationId) &&
        !actionableIds.has(parsed.elicitationId)
      );
    });
    if (additions.length > 0) {
      pendingElicitations = [...(listEvents ?? []), ...additions];
    }
  }
  return {
    ...list,
    ...detail,
    status: list.statusFromFrame ? list.status : detail.status,
    reply_state: list.reply_state !== undefined ? list.reply_state : detail.reply_state,
    parent_session_id: list.parent_session_id,
    runner_online: list.runner_online,
    host_online: list.host_online,
    hostObservation: list.hostObservation,
    liveness: list.liveness,
    state: list.state,
    idle_since: list.idle_since,
    next_wake_at: list.next_wake_at,
    background: list.background,
    possibly_stuck: list.possibly_stuck,
    pending_approval_ids: list.pending_approval_ids,
    pending_elicitation_key: list.pending_elicitation_key,
    pending_elicitations: pendingElicitations,
  };
}

/** Liveness belongs to the placement at observation time. */
export function boardSessionLiveness(
  session: BoardSession,
  rows: ReadonlyMap<string, BoardSession>,
) {
  const host = sessionHostId(session, rows);
  const observation = session.hostObservation;
  if (!observation || observation.hostId !== host) return "unknown";
  if (observation.runnerOnline === false || observation.hostOnline === false) return "offline";
  return observation.runnerOnline === true && (observation.hostOnline === true || !host)
    ? "live"
    : "unknown";
}

export function isSessionOffline(
  session: BoardSession | undefined,
  rows: ReadonlyMap<string, BoardSession>,
): boolean {
  if (!session) return false;
  const live = boardSessionLiveness(session, rows);
  if (live === "offline") return true;
  if (live === "live") return false;
  return session.runner_online === false || session.host_online === false;
}

export function isMovingBoardSession(
  row: BoardSession,
  rows: ReadonlyMap<string, BoardSession>,
  offlineHosts: ReadonlySet<string>,
  viewerId: string | null | undefined,
  now = Date.now(),
): boolean {
  if (row.owner != null && row.owner !== viewerId) return false;
  const state = sessionActivityState(row, now);
  if (state) return isMovingState(state);
  const hid = row.effective_host_id ?? row.host_id;
  if (hid && offlineHosts.has(hid)) return false;
  if (isSessionOffline(row, rows)) return false;
  return !row.archived && row.status !== "archived" && row.status === "running";
}

export interface SessionRow {
  session: DisplaySession;
  native?: BoardSession;
  task?: BoardTask;
  color: string;
  asOf?: string;
}

/** Share the full-board group collision order, including groups without sessions. */
export function boardGroupColors(tasks: BoardTask[]): Map<string, string> {
  const groups = new Map<string, string>(),
    used = new Map<string, Set<string>>();
  const colorFor = (task?: BoardTask) => {
    if (!task) return "var(--muted-foreground)";
    const source = task["omnigent.ai:source"],
      display = task["omnigent.ai:sourceDisplay"];
    const group = display?.identity?.groupId ?? task["omnigent.ai:group"]?.id ?? "";
    const key = JSON.stringify([source, group]);
    if (groups.has(key)) return groups.get(key)!;
    let hash = 0;
    for (const letter of `${source}/${group}`) hash = (hash * 31 + letter.charCodeAt(0)) >>> 0;
    const taken = used.get(source) ?? new Set<string>();
    // Probe from the hashed slot, preserving distinct groups within a source.
    let result = boardColors[hash % boardColors.length];
    for (let offset = 0; offset < boardColors.length; offset++) {
      const candidate = boardColors[(hash + offset) % boardColors.length];
      if (!taken.has(candidate)) {
        result = candidate;
        break;
      }
    }
    taken.add(result);
    used.set(source, taken);
    groups.set(key, result);
    return result;
  };
  for (const task of tasks) colorFor(task);
  return new Map(tasks.map((task) => [taskIdentity(task), colorFor(task)]));
}

/** Source identity stays source-owned; native observations replace its runtime tuple. */
export function boardSessionRows(
  tasks: BoardTask[],
  native: BoardSession[],
  sourceCaches?: Record<string, SourceCache>,
): SessionRow[] {
  const byId = new Map(native.map((session) => [session.id, session]));
  const tasksById = new Map(tasks.map((task) => [taskIdentity(task), task]));
  const rows = new Map<string, SessionRow>();
  const groupColors = boardGroupColors(tasks);
  const colorFor = (task?: BoardTask) =>
    task ? groupColors.get(taskIdentity(task))! : "var(--muted-foreground)";
  for (const task of tasks) {
    for (const source of task["omnigent.ai:sourceDisplay"]?.sessions ?? []) {
      if (rows.has(source.id)) continue;
      const linked = tasksById.get(JSON.stringify([source.task.source, source.task.uid]));
      rows.set(source.id, {
        session: mergeDisplaySession(source, byId.get(source.id)),
        native: byId.get(source.id),
        task: linked,
        color: colorFor(linked),
        asOf: byId.has(source.id)
          ? undefined
          : sourceCaches?.[task["omnigent.ai:source"]]?.display.asOf,
      });
    }
  }
  for (const session of native) {
    const supplied = rows.get(session.id);
    const steps = session.todos?.map((todo, index) => ({
      id: String(index),
      kind: "plan",
      label: todo.content,
      state:
        todo.status === "completed"
          ? ("done" as const)
          : todo.status === "in_progress"
            ? ("current" as const)
            : ("future" as const),
    }));
    if (supplied) {
      supplied.session = { ...supplied.session, steps: supplied.session.steps ?? steps };
      continue;
    }
    rows.set(session.id, {
      session: {
        ...mergeDisplaySession(
          {
            id: session.id,
            task: { source: "", uid: "" },
            role: session.parent_session_id ? "child" : "peer",
            parentId: session.parent_session_id ?? undefined,
            agentId: session.agent_id ?? "",
            label: session.title || session.id,
            title: session.title || session.id,
            host: session.host_id ?? undefined,
            model: session.reported_model ?? undefined,
            status: "idle",
            createdAt: "",
            lastActivityAt: "",
          },
          session,
        ),
        steps,
        now:
          session.todos?.find((todo) => todo.status === "in_progress")?.activeForm ??
          session.last_message_preview ??
          undefined,
        last: session.last_message_preview ?? undefined,
        cost:
          session.total_cost_usd == null
            ? undefined
            : { amount: session.total_cost_usd, kind: "actual" },
      },
      native: session,
      color: colorFor(),
    });
  }
  const nativeOrder = new Map(native.map((session, index) => [session.id, index]));
  return [...rows.values()]
    .map((row, index) => ({ row, index }))
    .sort(
      (a, b) =>
        (nativeOrder.get(a.row.session.id) ?? native.length + a.index) -
        (nativeOrder.get(b.row.session.id) ?? native.length + b.index),
    )
    .map(({ row }) => row);
}

/** Clip text to at most maxCols display columns, using the board's shared width rule. */
export function clipDisplayColumns(text: string, maxCols = MAX_DISPLAY_COLUMNS): string {
  return clipDisplayWidth(text.trim(), maxCols);
}

/** Determine whether a session actually waits on the user vs routed to its parent. */
export function sessionWaitingState(
  row: SessionRow,
  replyTier?: string,
  offline = false,
  replyTierEnabled = true,
): SessionWaitingState {
  const { session, native } = row;
  if (session.status === "archived" || native?.archived || offline) {
    return { needsMe: false, offeredToParent: false, questions: [] };
  }
  const pendingEntries = (native?.pending_elicitations ?? []).flatMap((raw) => {
    const event = parseEvent("response.elicitation_request", raw);
    if (event?.type !== "elicitation_request") return [];
    return [
      {
        event,
        isParentOffered: event.triage?.state === "offered" && !isBlindRawPrompt(raw),
      },
    ];
  });

  const hasAuthoritativeIndex = native?.pending_approval_ids !== undefined;
  const indexedIds = native?.pending_approval_ids ?? [];
  const indexedSet = new Set(indexedIds);
  // The authoritative pending_approval_ids index always wins over cached offered-to-parent events.
  const offeredEvents = pendingEntries
    .filter(
      ({ event, isParentOffered }) =>
        isParentOffered && (!hasAuthoritativeIndex || !indexedSet.has(event.elicitationId)),
    )
    .map(({ event }) => event);
  const userEvents = pendingEntries
    .filter(
      ({ event, isParentOffered }) =>
        !isParentOffered && (!hasAuthoritativeIndex || indexedSet.has(event.elicitationId)),
    )
    .map(({ event }) => event);

  const explicitQuestions = [
    ...userEvents.map((event) => ({ id: event.elicitationId, text: event.message })),
    ...(session.questions ?? []),
  ];
  const dedupQuestions: { id: string; text: string }[] = [];
  const seenQ = new Set<string>();
  for (const q of explicitQuestions) {
    if (seenQ.has(q.id)) continue;
    seenQ.add(q.id);
    dedupQuestions.push(q);
  }

  // Server excludes offered-to-parent cards from pending_approval_ids while keeping them in detail events.
  const allPendingOffered =
    offeredEvents.length > 0 &&
    userEvents.length === 0 &&
    indexedIds.length === 0 &&
    !(session.questions?.length ?? 0);

  if (allPendingOffered) {
    return { needsMe: false, offeredToParent: true, questions: [] };
  }

  const hasUserCard =
    userEvents.length > 0 ||
    indexedIds.length > 0 ||
    (session.questions?.length ?? 0) > 0 ||
    (!hasAuthoritativeIndex && (native?.pending_elicitations_count ?? 0) > offeredEvents.length) ||
    (!hasAuthoritativeIndex && Boolean(session.need)) ||
    (!hasAuthoritativeIndex && native?.status === "waiting") ||
    (!native && Boolean(session.need));

  if (hasUserCard) {
    return {
      needsMe: true,
      kind: "card",
      offeredToParent: false,
      elicitationId: userEvents[0]?.elicitationId ?? indexedIds[0],
      questions: dedupQuestions,
    };
  }

  const needsReply =
    replyTierEnabled &&
    (replyTier !== undefined
      ? replyTier === "needsReply"
      : !native?.parent_session_id &&
        native?.status === "idle" &&
        native?.reply_state === "needs_reply");

  if (needsReply) {
    return { needsMe: true, kind: "reply", offeredToParent: false, questions: [] };
  }

  return { needsMe: false, offeredToParent: false, questions: [] };
}

/** D2 plan summary: progress over the session's reported TODO steps, null when absent. */
export function sessionPlanSummary(session: DisplaySession): SessionPlanSummary | null {
  const steps = session.steps;
  if (!steps || steps.length === 0) return null;
  const done = steps.filter((step) => step.state === "done").length;
  const current = steps.find((step) => step.state === "current");
  return {
    done,
    total: steps.length,
    percent: Math.round((done / steps.length) * 100),
    currentLabel: current?.label,
  };
}

/** Single-line muted preview text for a session row. */
export function sessionPreviewText(row: SessionRow): string {
  const raw =
    row.session.status === "archived"
      ? (row.session.last ?? row.native?.last_message_preview ?? "")
      : (row.session.now ?? row.native?.last_message_preview ?? row.session.last ?? "");
  return raw.replace(/\s+/g, " ").trim();
}

export function sessionActivityTimestamp(row: SessionRow): number {
  const candidates = [
    row.session.archivedAt ? Date.parse(row.session.archivedAt) : Number.NaN,
    row.session.lastActivityAt ? Date.parse(row.session.lastActivityAt) : Number.NaN,
    row.native?.updated_at != null ? row.native.updated_at * 1000 : Number.NaN,
    row.session.createdAt ? Date.parse(row.session.createdAt) : Number.NaN,
  ];
  for (const ts of candidates) {
    if (Number.isFinite(ts) && ts > 0) return ts;
  }
  return 0;
}

export interface SessionFilterOptions {
  stoppedIds?: ReadonlyMap<string, BoardSession>;
  scope: SessionScope | LegacySessionScope;
  query: string;
  hostFilter: string;
  sort: SessionSort;
  projectNames: ReadonlyMap<string, string>;
  hostLabels: ReadonlyMap<string, string>;
  hostIds?: ReadonlyMap<string, string | undefined>;
  replyTiers?: ReadonlyMap<string, string | undefined>;
  replyTierEnabled?: boolean;
  now?: number;
  viewer?: string | null;
  legacy?: boolean;
  offlineHosts?: ReadonlySet<string>;
}

const EMPTY_HOST_SET: ReadonlySet<string> = new Set();

export function sessionFamilyView(
  rows: SessionRow[],
  asOf: string,
  options: SessionFilterOptions,
): { families: SessionFamily[]; counts: Record<SessionScope | LegacySessionScope, number> } {
  const byId = new Map(rows.map((row) => [row.session.id, row]));
  const nativeById = new Map(
    rows.flatMap((row) => (row.native ? ([[row.native.id, row.native]] as const) : [])),
  );
  const offlineIds = new Set(
    rows.filter((row) => isSessionOffline(row.native, nativeById)).map((row) => row.session.id),
  );
  const unarchivedIds = new Set(
    rows.filter((row) => row.session.status !== "archived").map((row) => row.session.id),
  );
  const onlineIds = new Set(
    rows
      .filter((row) => row.session.status !== "archived" && !offlineIds.has(row.session.id))
      .map((row) => row.session.id),
  );
  const belongsToViewer = (row: SessionRow) =>
    row.native?.owner == null || row.native.owner === options.viewer;
  const offlineHosts = options.offlineHosts ?? EMPTY_HOST_SET;
  const moving = (row: SessionRow) => {
    if (row.native) {
      return isMovingBoardSession(
        row.native,
        nativeById,
        offlineHosts,
        options.viewer,
        options.now,
      );
    }
    return (
      belongsToViewer(row) && onlineIds.has(row.session.id) && row.session.status === "running"
    );
  };
  const stopped = (row: SessionRow) =>
    belongsToViewer(row) &&
    (!options.stoppedIds || options.stoppedIds.has(row.session.id)) &&
    !!row.native &&
    visibleStoppedSession(row.native, options.now ?? Date.now());
  const archived = (row: SessionRow) => !unarchivedIds.has(row.session.id);
  const replyTierEnabled = options.replyTierEnabled ?? true;
  const waitingById = new Map(
    rows.map((row) => [
      row.session.id,
      sessionWaitingState(
        row,
        options.replyTiers?.get(row.session.id),
        offlineIds.has(row.session.id),
        replyTierEnabled,
      ),
    ]),
  );

  // Build parent -> children map for running propagation (an idle/offline parent with a live active child stays visible).
  const childrenByParent = new Map<string, string[]>();
  for (const row of rows) {
    const parentId = row.session.parentId;
    if (parentId && byId.has(parentId) && parentId !== row.session.id) {
      const list = childrenByParent.get(parentId);
      if (list) list.push(row.session.id);
      else childrenByParent.set(parentId, [row.session.id]);
    }
  }

  const runningMemo = new Map<string, boolean>();
  const visiting = new Set<string>();
  const isRunningSession = (id: string): boolean => {
    const cached = runningMemo.get(id);
    if (cached !== undefined) return cached;
    if (visiting.has(id)) return false;
    visiting.add(id);
    const row = byId.get(id);
    if (!row || row.session.status === "archived") {
      visiting.delete(id);
      runningMemo.set(id, false);
      return false;
    }
    const direct =
      !offlineIds.has(id) &&
      (row.session.status === "running" || Boolean(waitingById.get(id)?.needsMe));
    let result = direct;
    if (!result) {
      for (const childId of childrenByParent.get(id) ?? []) {
        if (isRunningSession(childId)) {
          result = true;
          break;
        }
      }
    }
    visiting.delete(id);
    runningMemo.set(id, result);
    return result;
  };

  for (const row of rows) isRunningSession(row.session.id);

  const counts: Record<SessionScope | LegacySessionScope, number> = {
    move: rows.filter(moving).length,
    stop: rows.filter(stopped).length,
    archived: rows.filter(archived).length,
    run: rows.filter((row) => isRunningSession(row.session.id)).length,
    alive: onlineIds.size,
    me: rows.filter(
      (row) => onlineIds.has(row.session.id) && Boolean(waitingById.get(row.session.id)?.needsMe),
    ).length,
    all: options.legacy ? rows.length : unarchivedIds.size,
  };

  const queryText = options.query.trim().toLowerCase();
  const matchesQuery = (row: SessionRow) => {
    if (!queryText) return true;
    const projectName = row.native?.project_id
      ? (options.projectNames.get(row.native.project_id) ?? "")
      : "";
    const hostText = options.hostLabels.get(row.session.id) ?? row.session.host ?? "";
    const key =
      row.native?.linked_task?.key ??
      row.task?.["omnigent.ai:sourceDisplay"]?.identity?.key ??
      row.task?.["omnigent.ai:key"] ??
      "";
    const taskTitle =
      row.native?.linked_task?.title ??
      row.task?.["omnigent.ai:sourceDisplay"]?.identity?.label ??
      row.task?.title ??
      "";
    const haystack = [
      row.session.title,
      row.session.label,
      key,
      taskTitle,
      projectName,
      hostText,
      sessionPreviewText(row),
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(queryText);
  };

  const matchesHost = (row: SessionRow) => {
    if (!options.hostFilter) return true;
    const resolvedId =
      options.hostIds?.get(row.session.id) ??
      (row.native ? sessionHostId(row.native, nativeById) : undefined) ??
      row.session.host ??
      "";
    const label = options.hostLabels.get(row.session.id) ?? "";
    return resolvedId === options.hostFilter || label === options.hostFilter;
  };

  const matchesScope = (row: SessionRow) => {
    if (options.scope === "move") return moving(row);
    if (options.scope === "stop") return stopped(row);
    if (options.scope === "archived") return archived(row);
    if (options.scope === "all") return options.legacy || !archived(row);
    if (options.scope === "run") return isRunningSession(row.session.id);
    if (options.scope === "alive") return onlineIds.has(row.session.id);
    return onlineIds.has(row.session.id) && Boolean(waitingById.get(row.session.id)?.needsMe);
  };

  const visibleRow = (row: SessionRow) =>
    matchesScope(row) && matchesQuery(row) && matchesHost(row);

  // Build cycle-safe tree over unarchived rows (or all in "all") so offline parents remain family context for live children.
  if (options.scope === "archived") {
    return { counts, families: rows.filter(archived).map((root) => ({ root, children: [] })) };
  }
  const treeInput = rows.filter(
    (row) => (options.legacy && options.scope === "all") || !archived(row),
  );
  const rank = (row: SessionRow) => {
    const waiting = waitingById.get(row.session.id);
    if (waiting?.needsMe) return 0;
    if (offlineIds.has(row.session.id)) return 3;
    const obs = sessionObservation(row.session, row.asOf ?? asOf).state;
    return { waiting: 0, stale: 1, failed: 1, running: 2, idle: 3, archived: 4 }[obs] ?? 3;
  };
  const ordered = treeInput
    .map((row, index) => ({ row, index }))
    .sort((a, b) => rank(a.row) - rank(b.row) || a.index - b.index);

  const treeIds = new Set(treeInput.map((row) => row.session.id));
  const tree = sessionTree(
    ordered.map(({ row }) => {
      const parentId = row.session.parentId;
      const keepParent = Boolean(parentId && treeIds.has(parentId));
      return {
        id: row.session.id,
        status: row.session.status,
        parent_session_id: keepParent ? parentId : undefined,
      };
    }),
  );

  const rawFamilies: SessionFamily[] = [];
  let current: SessionFamily | undefined;
  for (const entry of tree) {
    const row = byId.get(entry.session.id)!;
    if (entry.depth === 0) {
      current = { root: row, children: [] };
      rawFamilies.push(current);
    } else {
      current?.children.push({ row, depth: entry.depth });
    }
  }

  const families: SessionFamily[] = [];
  for (const family of rawFamilies) {
    const visibleChildren = family.children.filter((child) => visibleRow(child.row));
    if (!visibleRow(family.root) && visibleChildren.length === 0) continue;
    families.push({
      root: family.root,
      children: visibleChildren,
      ...(options.scope === "stop" && !stopped(family.root) ? { contextOnly: true } : {}),
    });
  }

  const familyTimestamp = (family: SessionFamily) =>
    Math.max(
      sessionActivityTimestamp(family.root),
      ...family.children.map((child) => sessionActivityTimestamp(child.row)),
    );
  const familyNeedsMe = (family: SessionFamily) =>
    Boolean(waitingById.get(family.root.session.id)?.needsMe) ||
    family.children.some((child) => Boolean(waitingById.get(child.row.session.id)?.needsMe));
  const familyProject = (family: SessionFamily) =>
    family.root.native?.project_id
      ? (options.projectNames.get(family.root.native.project_id) ?? "")
      : "";

  const originalIndex = new Map(rows.map((row, index) => [row.session.id, index]));
  const stoppedAt = (row: SessionRow) =>
    stopped(row) ? (row.native?.idle_since ?? row.native?.updated_at ?? Infinity) : Infinity;
  const firstStop = (family: SessionFamily) =>
    Math.min(stoppedAt(family.root), ...family.children.map(({ row }) => stoppedAt(row)));
  families.sort((a, b) => {
    if (options.sort === "longest" && options.scope === "stop") {
      const diff = firstStop(a) - firstStop(b);
      if (diff) return diff;
    } else if (options.sort === "me") {
      const diff = Number(familyNeedsMe(b)) - Number(familyNeedsMe(a));
      if (diff !== 0) return diff;
    } else if (options.sort === "proj") {
      const diff = familyProject(a).localeCompare(familyProject(b));
      if (diff !== 0) return diff;
    }
    const tsDiff = familyTimestamp(b) - familyTimestamp(a);
    if (tsDiff !== 0) return tsDiff;
    return (
      (originalIndex.get(a.root.session.id) ?? 0) - (originalIndex.get(b.root.session.id) ?? 0)
    );
  });

  return { families, counts };
}

/** Pack session families into pages within both family and visible-row hydration budgets. */
export function paginateSessionFamilies(
  families: SessionFamily[],
  maxFamilies = 20,
  maxRows = 24,
  childrenPerPage = 8,
): SessionFamily[][] {
  if (families.length === 0) return [];
  const pages: SessionFamily[][] = [];
  let page: SessionFamily[] = [];
  let rowCount = 0;
  for (const family of families) {
    const weight = 1 + Math.min(childrenPerPage, family.children.length);
    if (page.length > 0 && (page.length >= maxFamilies || rowCount + weight > maxRows)) {
      pages.push(page);
      page = [];
      rowCount = 0;
    }
    page.push(family);
    rowCount += weight;
  }
  if (page.length > 0) pages.push(page);
  return pages;
}

/** Shared S16c stopped-row tag: returns a task's recorded waiting note when linked session is stopped/failed. */
export function stoppedSessionWaitingNote(
  task: BoardTask | undefined,
  session: BoardSession | undefined,
  nowMs = Date.now(),
): string | undefined {
  if (!task || !isOpenTask(task)) return undefined;
  const waiting = task["omnigent.ai:waiting"];
  if (!waiting || waiting.on !== "user") return undefined;
  if (!session) return undefined;
  const live =
    session.livenessState ?? (typeof session.liveness === "string" ? session.liveness : undefined);
  const stopped =
    live === "stopped" ||
    live === "failed" ||
    session.status === "failed" ||
    (session.state === "idle" &&
      (session.next_wake_at == null || session.next_wake_at * 1000 > nowMs + 86_400_000) &&
      (session.idle_since == null || session.idle_since * 1000 <= nowMs - 120_000));
  if (!stopped) return undefined;
  return waiting.note || t("card.waitingNoteDefault");
}

/** S9 reverse-index read: fetched on demand only when a session detail is opened. */
export async function fetchSessionBoundTasks(
  sessionId: string,
  cursor?: string,
  limit = 20,
): Promise<SessionBoundTasksPage> {
  const params = new URLSearchParams({ session: sessionId, limit: String(limit) });
  if (cursor) params.set("cursor", cursor);
  return readBoardJson<SessionBoundTasksPage>(`/v1/me/tasks/by-session?${params}`);
}
