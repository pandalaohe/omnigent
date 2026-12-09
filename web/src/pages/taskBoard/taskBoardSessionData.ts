import { parseEvent } from "@/lib/sse";
import { readBoardJson, taskIdentity, type BoardTask } from "./taskBoardData";
import { mergeDisplaySession, sessionObservation, type DisplaySession } from "./taskBoardDisplay";
import { sessionHostId, sessionTree, type BoardSession } from "./taskBoardNative";
import { DAY } from "./taskBoardRouteData";
import type { SourceCache } from "./taskBoardSnapshotData";
import { boardColors } from "./taskBoardVisual";

export type SessionScope = "run" | "alive" | "me" | "all";
export type SessionSort = "recent" | "me" | "proj";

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

/** The session stream and prompt snapshots own liveness and indexed approvals. */
export function mergeBoardSessionDetail(list: BoardSession, detail?: BoardSession): BoardSession {
  if (!detail || (detail.updated_at ?? 0) < (list.updated_at ?? 0)) return list;
  return {
    ...list,
    ...detail,
    status: list.statusFromFrame ? list.status : detail.status,
    parent_session_id: list.parent_session_id,
    runner_online: list.runner_online,
    host_online: list.host_online,
    liveness: list.liveness,
    pending_approval_ids: list.pending_approval_ids,
    pending_elicitation_key: list.pending_elicitation_key,
    pending_elicitations: list.pending_elicitations,
  };
}

/** Liveness belongs to the placement at observation time. */
export function boardSessionLiveness(
  session: BoardSession,
  rows: ReadonlyMap<string, BoardSession>,
) {
  const host = sessionHostId(session, rows);
  const observation = session.liveness;
  if (!observation || observation.hostId !== host) return "unknown";
  if (observation.runnerOnline === false || observation.hostOnline === false) return "offline";
  return observation.runnerOnline === true && (observation.hostOnline === true || !host)
    ? "live"
    : "unknown";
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

/** East Asian wide and emoji code points count as 2 display columns, others as 1. */
export function charDisplayWidth(codePoint: number): number {
  if (
    (codePoint >= 0x1100 && codePoint <= 0x115f) ||
    codePoint === 0x2329 ||
    codePoint === 0x232a ||
    (codePoint >= 0x2e80 && codePoint <= 0xa4cf && codePoint !== 0x303f) ||
    (codePoint >= 0xac00 && codePoint <= 0xd7a3) ||
    (codePoint >= 0xf900 && codePoint <= 0xfaff) ||
    (codePoint >= 0xfe10 && codePoint <= 0xfe19) ||
    (codePoint >= 0xfe30 && codePoint <= 0xfe6f) ||
    (codePoint >= 0xff00 && codePoint <= 0xff60) ||
    (codePoint >= 0xffe0 && codePoint <= 0xffe6) ||
    (codePoint >= 0x1f300 && codePoint <= 0x1fbff) ||
    (codePoint >= 0x20000 && codePoint <= 0x3fffd)
  ) {
    return 2;
  }
  return 1;
}

/** Clip text to at most maxCols display columns, appending an ellipsis when trimmed. */
export function clipDisplayColumns(text: string, maxCols = 20): string {
  const clean = text.trim();
  let width = 0;
  let out = "";
  let clipped = false;
  for (const ch of clean) {
    const cp = ch.codePointAt(0) ?? 0;
    const w = charDisplayWidth(cp);
    if (width + w > maxCols) {
      clipped = true;
      break;
    }
    width += w;
    out += ch;
  }
  if (!clipped) return clean;
  // Reserve 1 column for the ellipsis character.
  while (out.length > 0 && width > maxCols - 1) {
    const chars = Array.from(out);
    const removed = chars.pop()!;
    width -= charDisplayWidth(removed.codePointAt(0) ?? 0);
    out = chars.join("");
  }
  return `${out}…`;
}

/** Determine whether a session actually waits on the user vs routed to its parent. */
export function sessionWaitingState(row: SessionRow, replyTier?: string): SessionWaitingState {
  const { session, native } = row;
  if (session.status === "archived" || native?.archived) {
    return { needsMe: false, offeredToParent: false, questions: [] };
  }
  const pendingEvents = (native?.pending_elicitations ?? [])
    .map((raw) => parseEvent("response.elicitation_request", raw))
    .filter(
      (
        event,
      ): event is Extract<
        NonNullable<ReturnType<typeof parseEvent>>,
        { type: "elicitation_request" }
      > => event?.type === "elicitation_request",
    );
  const offeredEvents = pendingEvents.filter((event) => event.triage?.state === "offered");
  const userEvents = pendingEvents.filter((event) => event.triage?.state !== "offered");

  const indexedIds = native?.pending_approval_ids ?? [];
  const offeredIds = new Set(offeredEvents.map((event) => event.elicitationId));
  const unresolvedIndexed = indexedIds.filter((id) => !offeredIds.has(id));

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

  const allPendingOffered =
    offeredEvents.length > 0 &&
    userEvents.length === 0 &&
    unresolvedIndexed.length === 0 &&
    !(session.questions?.length ?? 0);

  if (allPendingOffered) {
    return { needsMe: false, offeredToParent: true, questions: [] };
  }

  const hasUserCard =
    userEvents.length > 0 ||
    unresolvedIndexed.length > 0 ||
    (session.questions?.length ?? 0) > 0 ||
    (native?.pending_elicitations_count ?? 0) > offeredEvents.length ||
    Boolean(session.need) ||
    native?.status === "waiting";

  if (hasUserCard) {
    return {
      needsMe: true,
      kind: "card",
      offeredToParent: false,
      elicitationId: userEvents[0]?.elicitationId ?? unresolvedIndexed[0],
      questions: dedupQuestions,
    };
  }

  const needsReply =
    replyTier === "needsReply" ||
    (!native?.parent_session_id &&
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
  scope: SessionScope;
  query: string;
  hostFilter: string;
  sort: SessionSort;
  projectNames: ReadonlyMap<string, string>;
  hostLabels: ReadonlyMap<string, string>;
  replyTiers?: ReadonlyMap<string, string | undefined>;
}

export function sessionFamilyView(
  rows: SessionRow[],
  asOf: string,
  options: SessionFilterOptions,
): { families: SessionFamily[]; counts: Record<SessionScope, number> } {
  const byId = new Map(rows.map((row) => [row.session.id, row]));
  const aliveIds = new Set(
    rows.filter((row) => row.session.status !== "archived").map((row) => row.session.id),
  );
  const waitingById = new Map(
    rows.map((row) => [
      row.session.id,
      sessionWaitingState(row, options.replyTiers?.get(row.session.id)),
    ]),
  );

  // Build parent -> children map for running propagation (a parent with a running/waiting descendant stays in Running).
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
    const direct = row.session.status === "running" || Boolean(waitingById.get(id)?.needsMe);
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

  const counts: Record<SessionScope, number> = {
    run: rows.filter((row) => isRunningSession(row.session.id)).length,
    alive: aliveIds.size,
    me: rows.filter(
      (row) => aliveIds.has(row.session.id) && waitingById.get(row.session.id)?.needsMe,
    ).length,
    all: rows.length,
  };

  const queryText = options.query.trim().toLowerCase();
  const matchesQuery = (row: SessionRow) => {
    if (!queryText) return true;
    const projectName = row.native?.project_id
      ? (options.projectNames.get(row.native.project_id) ?? "")
      : "";
    const hostText = options.hostLabels.get(row.session.id) ?? row.session.host ?? "";
    const key =
      row.task?.["omnigent.ai:sourceDisplay"]?.identity?.key ?? row.task?.["omnigent.ai:key"] ?? "";
    const taskTitle =
      row.task?.["omnigent.ai:sourceDisplay"]?.identity?.label ?? row.task?.title ?? "";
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
    const hostId = row.native?.host_id ?? row.session.host ?? "";
    const label = options.hostLabels.get(row.session.id) ?? "";
    return hostId === options.hostFilter || label === options.hostFilter;
  };

  const matchesScope = (row: SessionRow) => {
    if (options.scope === "all") return true;
    if (options.scope === "run") return isRunningSession(row.session.id);
    if (options.scope === "alive") return aliveIds.has(row.session.id);
    return aliveIds.has(row.session.id) && Boolean(waitingById.get(row.session.id)?.needsMe);
  };

  const visibleRow = (row: SessionRow) =>
    matchesScope(row) && matchesQuery(row) && matchesHost(row);

  // Build cycle-safe tree over all rows (or alive rows when not in "all" so a live child under an archived parent promotes cleanly).
  const treeInput = rows.filter((row) => options.scope === "all" || aliveIds.has(row.session.id));
  const rank = (row: SessionRow) => {
    const waiting = waitingById.get(row.session.id);
    if (waiting?.needsMe) return 0;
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
    families.push({ root: family.root, children: visibleChildren });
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
  families.sort((a, b) => {
    if (options.sort === "me") {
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

/** The incumbent cycle-safe tree keeps orphaned and cyclic components reachable. */
export function sessionGroups(rows: SessionRow[], asOf: string) {
  const live = rows.filter((row) => row.session.status !== "archived");
  const cutoff = Date.parse(asOf) - 3 * DAY;
  const recent = rows.filter(
    ({ session }) =>
      session.status === "archived" &&
      Date.parse(session.archivedAt ?? session.lastActivityAt) >= cutoff,
  );
  const liveIds = new Set(live.map((row) => row.session.id));
  const rank = (row: SessionRow) =>
    ({ waiting: 0, stale: 1, failed: 1, running: 2, idle: 3, archived: 4 })[
      sessionObservation(row.session, row.asOf ?? asOf).state
    ] ?? 3;
  const retained = [...live, ...recent];
  const byId = new Map(retained.map((row) => [row.session.id, row]));
  const ordered = retained
    .map((row, index) => ({ row, index }))
    .sort((a, b) => rank(a.row) - rank(b.row) || a.index - b.index);
  const tree = sessionTree(
    ordered.map(({ row }) => {
      const parentId = row.session.parentId;
      // A live child must remain visible when its parent has been archived.
      const keepParent = row.session.status === "archived" || (parentId && liveIds.has(parentId));
      return {
        id: row.session.id,
        status: row.session.status,
        parent_session_id: keepParent ? parentId : undefined,
      };
    }),
  );
  const groups: { root: SessionRow; children: { row: SessionRow; depth: number }[] }[] = [];
  let visibleRoot: (typeof groups)[number] | undefined;
  for (const entry of tree) {
    const row = byId.get(entry.session.id)!;
    if (!entry.depth) {
      visibleRoot = row.session.status === "archived" ? undefined : { root: row, children: [] };
      if (visibleRoot) groups.push(visibleRoot);
    } else {
      visibleRoot?.children.push({ row, depth: entry.depth });
    }
  }
  const order = new Map(live.map((row, index) => [row.session.id, index]));
  groups.sort(
    (a, b) =>
      Number(a.root.session.role !== "root") - Number(b.root.session.role !== "root") ||
      order.get(a.root.session.id)! - order.get(b.root.session.id)!,
  );
  return groups;
}

export function archivedToday(rows: SessionRow[], now: number) {
  const day = new Date(now).toDateString();
  return rows.filter(
    ({ session }) =>
      session.status === "archived" &&
      session.archivedAt &&
      new Date(session.archivedAt).toDateString() === day,
  );
}

export function recentSessionFacts(tasks: BoardTask[]) {
  const byId = new Map(tasks.map((task) => [taskIdentity(task), task]));
  const events = tasks.flatMap((task) =>
    (task["omnigent.ai:sourceDisplay"]?.events ?? [])
      .filter((event) => event.kind !== "commit")
      .flatMap((event) => {
        const linked = byId.get(JSON.stringify([event.task.source, event.task.uid]));
        return linked ? [{ task: linked, event }] : [];
      }),
  );
  const quotes = tasks.flatMap((task) =>
    (task["omnigent.ai:sourceDisplay"]?.quotes ?? [])
      .filter((quote) => quote.text.length > 8 && quote.showInSummary !== false)
      .flatMap((quote) => {
        const linked = byId.get(JSON.stringify([quote.task.source, quote.task.uid]));
        return linked ? [{ task: linked, quote }] : [];
      }),
  );
  events.sort(
    (a, b) =>
      b.event.at.replace(/Z$/, "").localeCompare(a.event.at.replace(/Z$/, "")) ||
      (a.event.rank ?? 0) - (b.event.rank ?? 0),
  );
  quotes.sort(
    (a, b) =>
      (b.quote.date ?? b.quote.at ?? "").localeCompare(a.quote.date ?? a.quote.at ?? "") ||
      (a.quote.rank ?? 0) - (b.quote.rank ?? 0),
  );
  return { events: events.slice(0, 7), quotes: quotes.slice(0, 3) };
}
