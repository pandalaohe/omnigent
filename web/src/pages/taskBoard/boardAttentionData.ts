import type { BoardTask } from "./taskBoardData";
import { isOpenTask, taskIdentity } from "./taskBoardData";
import { parseEvent } from "@/lib/sse";
import { mergeDisplaySession, sessionObservation, type DisplaySession } from "./taskBoardDisplay";
import type { BoardSession } from "./taskBoardNative";
import { DAY, HOUR } from "./taskBoardRouteData";
import { boardSessionLiveness } from "./taskBoardSessionData";
import { t } from "./taskBoardText";
import type { BoardTaskState } from "./boardTags";
import {
  isWatchedAttentionEligible,
  taskRef,
  type AttentionRowRecord,
  type ReminderReceiptRecord,
} from "./taskAttentionApi";

export function countWaitingRows(waiting: AttentionRow[]): number {
  return waiting.filter((row) => !row.placeholder && row.state !== "forReview").length;
}

export function sessionReplyTier(session: BoardSession) {
  if (
    session.parent_session_id ||
    session.archived ||
    session.status !== "idle" ||
    session.pending_approval_ids?.length ||
    session.pending_elicitations_count
  )
    return undefined;
  if (session.reply_state === "needs_reply") return "needsReply";
  if (session.reply_state === "done_for_review" || session.reply_state === "unknown")
    return "forReview";
  return undefined;
}

export interface AttentionRow {
  id: string;
  text: string;
  caption: string;
  session?: DisplaySession;
  task?: BoardTask;
  toolRunning?: boolean;
  placeholder?: boolean;
  elicitationId?: string;
  offeredTo?: string;
  native?: BoardSession;
  continuation?: BoardSession;
  continuationLive?: boolean;
  group?: string;
  from?: string;
  at?: number;
  state?: BoardTaskState;
  watchedKind?: "stalled" | "overdue" | "unconfirmedReminder";
  effectiveExpectedBy?: number | null;
}
/** Source identity is explicit; native observations replace the runtime tuple as a unit. */
export interface ActionableSessionPrompt {
  id: string;
  text: string;
  session: BoardSession;
  placeholder: boolean;
  offeredTo?: string;
}

/**
 * Collect actionable pending question prompts from native sessions using the same
 * event-ID deduplication, offered-triage exclusion, origin validation, and placeholder
 * counting rules across Attention and Overview.
 */
export function collectActionableSessionPrompts(
  native: BoardSession[],
  tasks: BoardTask[] = [],
): ActionableSessionPrompt[] {
  const nativeById = new Map(native.map((session) => [session.id, session]));
  const linked = new Map<string, BoardTask[]>();
  for (const task of tasks) {
    const ids = new Set([
      ...(task["omnigent.ai:sourceDisplay"]?.sessions ?? []).map((session) => session.id),
      ...(task["omnigent.ai:workedBy"] ?? []).map((span) => span.session),
    ]);
    for (const id of ids) {
      const current = linked.get(id);
      if (current) current.push(task);
      else linked.set(id, [task]);
    }
  }
  const promptSession = (id: string) => {
    const session = nativeById.get(id);
    const taskLinks = linked.get(id);
    return session &&
      !session.archived &&
      session.status !== "archived" &&
      (!taskLinks || taskLinks.some(isOpenTask))
      ? session
      : undefined;
  };
  const indexed = new Map<string, BoardSession>();
  for (const row of native) {
    if (row.archived || row.status === "archived") continue;
    for (const id of row.pending_approval_ids ?? []) indexed.set(id, row);
  }
  const byId = new Map<string, ActionableSessionPrompt>();
  const invalidOrigins = new Set<string>();
  const offeredIds = new Set<string>();
  for (const row of native) {
    if (row.archived || row.status === "archived") continue;
    const ids = new Set(row.pending_approval_ids);
    for (const raw of row.pending_elicitations ?? []) {
      const event = parseEvent("response.elicitation_request", raw);
      if (event?.type !== "elicitation_request" || !ids.has(event.elicitationId)) continue;
      const id = event.elicitationId;
      if (event.triage?.state === "offered") {
        offeredIds.add(id);
        continue;
      }
      if (byId.has(id)) continue;
      const origin = promptSession(event.targetSessionId ?? row.id);
      if (origin) {
        byId.set(id, {
          id,
          text: event.message || t("session.waiting"),
          session: origin,
          placeholder: false,
          offeredTo:
            event.triage && "rootSessionId" in event.triage
              ? event.triage.rootSessionId
              : undefined,
        });
      } else {
        invalidOrigins.add(id);
      }
    }
  }
  for (const [id, session] of indexed) {
    if (!byId.has(id) && !invalidOrigins.has(id) && !offeredIds.has(id)) {
      byId.set(id, {
        id,
        text: t("waiting.detailsLoading"),
        session,
        placeholder: true,
      });
    }
  }
  return [...byId.values()];
}

export function boardAttention(
  tasks: BoardTask[],
  native: BoardSession[],
  silent: Set<string>,
  now = Date.now(),
  replyTier = false,
  watchedAttention: AttentionRowRecord[] = [],
  unconfirmedReminders: ReminderReceiptRecord[] = [],
) {
  const nativeById = new Map(native.map((session) => [session.id, session]));
  const supplied = new Map<string, DisplaySession>();
  const sourceTasks = new Map<string, BoardTask>();
  for (const task of tasks)
    for (const session of task["omnigent.ai:sourceDisplay"]?.sessions ?? [])
      if (!supplied.has(session.id)) {
        supplied.set(session.id, mergeDisplaySession(session, nativeById.get(session.id)));
        sourceTasks.set(session.id, task);
      }
  for (const session of native)
    if (!supplied.has(session.id))
      supplied.set(
        session.id,
        mergeDisplaySession(
          {
            id: session.id,
            task: { source: "", uid: "" },
            role: "peer",
            agentId: "",
            label: session.title || session.id,
            title: session.title || session.id,
            status: "idle",
            createdAt: "",
            lastActivityAt: "",
          },
          session,
        ),
      );
  const waiting: AttentionRow[] = [],
    anomalies: AttentionRow[] = [],
    running: AttentionRow[] = [];
  const asOf = new Date(now).toISOString();
  const isRecent = (at: number) => now - DAY <= at && at <= now;
  const linked = new Map<string, BoardTask[]>();
  for (const task of tasks) {
    const ids = new Set([
      ...(task["omnigent.ai:sourceDisplay"]?.sessions ?? []).map((session) => session.id),
      ...(task["omnigent.ai:workedBy"] ?? []).map((span) => span.session),
    ]);
    for (const id of ids) {
      const current = linked.get(id);
      if (current) current.push(task);
      else linked.set(id, [task]);
    }
  }
  for (const prompt of collectActionableSessionPrompts(native, tasks)) {
    const display = supplied.get(prompt.session.id);
    if (!display || display.status === "archived") continue;
    waiting.push({
      id: prompt.id,
      text: prompt.text,
      caption: [display.title, display.host].filter(Boolean).join(" · "),
      session: display,
      placeholder: prompt.placeholder,
      elicitationId: prompt.id,
      offeredTo: prompt.offeredTo,
    });
  }
  for (const session of supplied.values()) {
    if (session.status === "archived") continue;
    const linkedTask = sourceTasks.get(session.id);
    const caption = [session.title, session.host].filter(Boolean).join(" · ");
    const target = {
      session,
      task: nativeById.has(session.id) ? undefined : linkedTask,
    };
    const observation = sessionObservation(session, asOf);
    const toolElapsed = session.tool ? (now - Date.parse(session.tool.startedAt)) / 1000 : null;
    const toolRunning =
      toolElapsed != null &&
      Number.isFinite(toolElapsed) &&
      toolElapsed >= 0 &&
      (session.tool!.limitSeconds == null || toolElapsed < session.tool!.limitSeconds);
    const stale = nativeById.has(session.id)
      ? silent.has(session.id)
      : observation.state === "stale";
    const lastActivity = Date.parse(session.lastActivityAt);
    const ended = nativeById.get(session.id)?.labels?.["omnigent.last_task_error_at"];
    const failureTime = ended ? Number(ended) * 1000 : Date.parse(session.endedAt ?? "");
    if (!linkedTask || isOpenTask(linkedTask)) {
      if (stale && isRecent(Date.parse(session.lastActivityAt) + HOUR / 3))
        anomalies.push({
          id: `${session.id}:silent`,
          text: t("sessions.silent"),
          caption,
          ...target,
        });
      if (
        isRecent(lastActivity) &&
        session.context != null &&
        session.compactAt != null &&
        session.compactAt > 0 &&
        session.context / session.compactAt >= 0.9
      )
        anomalies.push({
          id: `${session.id}:context`,
          text: t("band.context", {
            percent: Math.round((session.context / session.compactAt) * 100),
          }),
          caption,
          ...target,
        });
      if (session.nativeStatus === "failed" && isRecent(failureTime))
        anomalies.push({
          id: `${session.id}:failed`,
          text: t("session.failed"),
          caption,
          ...target,
        });
    }
    if (session.status === "running" && !stale)
      running.push({
        id: session.id,
        text: (toolRunning ? session.tool?.label : undefined) || session.now || session.title,
        caption,
        ...target,
        toolRunning,
      });
  }
  for (const task of tasks) {
    if (!isOpenTask(task)) continue;
    const display = task["omnigent.ai:sourceDisplay"];
    const caption = display?.identity?.label || task.title || task.uid;
    if (
      task["omnigent.ai:waiting"]?.on === "user" &&
      !waiting.some(
        (row) =>
          !row.placeholder &&
          row.session?.task.source === task["omnigent.ai:source"] &&
          row.session?.task.uid === task.uid,
      )
    )
      waiting.push({
        id: `${taskIdentity(task)}:wait`,
        text: task["omnigent.ai:waiting"]?.note || display?.need || caption,
        caption,
        task,
      });
    const failureTime = Math.max(
      Date.parse(task.progressUpdated ?? "") || 0,
      ...(display?.events ?? [])
        .filter((event) => event.kind === "outcome" && event.outcome === "failed")
        .map((event) => Date.parse(event.at) || 0),
    );
    if (display?.state === "failed" && isRecent(failureTime))
      anomalies.push({
        id: `${taskIdentity(task)}:failed`,
        text: display?.need || task.description || caption,
        caption,
        task,
      });
  }
  const tiers: AttentionRow[] = [];
  if (replyTier) {
    for (const row of nativeById.values()) {
      const state = sessionReplyTier(row);
      if (!state) continue;
      const session = supplied.get(row.id)!;
      tiers.push(
        describe(
          {
            id: `${session.id}:reply-tier`,
            text: session.title,
            caption: t(`legend.task.${state}`),
            session,
            task: sourceTasks.get(session.id) ?? linked.get(session.id)?.[0],
          },
          state,
        ),
      );
    }
  }
  const watchedTiers: AttentionRow[] = [];
  if (watchedAttention.length > 0) {
    const taskByRef = new Map(tasks.map((task) => [taskRef(task), task]));
    const alreadyWaitingRefs = new Set(
      waiting
        .map((row) => (row.task ? taskRef(row.task) : undefined))
        .filter((value): value is string => Boolean(value)),
    );
    const nowSec = now / 1000;
    for (const record of watchedAttention) {
      const task = taskByRef.get(record.ref) ?? record.item ?? undefined;
      if (!task || !isWatchedAttentionEligible(record, nowSec, task)) continue;
      if (alreadyWaitingRefs.has(record.ref)) continue;
      const watchedKind: "overdue" | "stalled" = record.overdue ? "overdue" : "stalled";
      const display = task["omnigent.ai:sourceDisplay"];
      const title = display?.identity?.label || task.title || task.uid;
      watchedTiers.push(
        describe(
          {
            id: `${taskIdentity(task)}:watched-${watchedKind}`,
            text: title,
            caption: t(`attn.tier.${watchedKind}`),
            task,
            watchedKind,
            effectiveExpectedBy: record.effective_expected_by ?? record.expected_by,
          },
          "waiting",
        ),
      );
    }
  }
  const unconfirmedRows: AttentionRow[] = [];
  if (unconfirmedReminders.length > 0) {
    const taskByRef = new Map(tasks.map((task) => [taskRef(task), task]));
    for (const entry of unconfirmedReminders) {
      const linkedTask = entry.ref ? taskByRef.get(entry.ref) : undefined;
      const targetSid = entry.target?.startsWith("session:")
        ? entry.target.slice("session:".length)
        : undefined;
      const linkedSession = targetSid ? supplied.get(targetSid) : undefined;
      unconfirmedRows.push(
        describe(
          {
            id: `unconfirmed-reminder:${entry.delivery_id ?? entry.event_id}`,
            text:
              entry.text || linkedTask?.title || entry.ref || t("attn.tier.unconfirmedReminder"),
            caption: t("attn.tier.unconfirmedReminder"),
            task: linkedTask,
            session: linkedSession,
            watchedKind: "unconfirmedReminder",
            at: Math.round(entry.time * 1000),
          },
          "waiting",
        ),
      );
    }
  }
  const clearedSinceYesterday = tasks.filter((task) => {
    if (isOpenTask(task)) return false;
    const closedAt = Date.parse(
      task.progressUpdated ?? task["omnigent.ai:closedSeen"] ?? task.updated ?? "",
    );
    return Number.isFinite(closedAt) && now - DAY <= closedAt && closedAt <= now;
  }).length;
  return {
    waiting: [
      ...waiting.map((row) => describe(row, "waiting")),
      ...unconfirmedRows,
      ...tiers.filter((row) => row.state === "needsReply"),
      ...watchedTiers,
      ...tiers.filter((row) => row.state === "forReview"),
    ],
    watchedCount: watchedTiers.length,
    clearedSinceYesterday,
    anomalies: anomalies.map((row) =>
      describe(row, row.id.endsWith(":failed") ? "failed" : "blocked"),
    ),
    running: running.map((row) => describe(row, "running")),
    idle: [...supplied.values()].filter((session) => session.status === "idle").length,
  };

  function describe(row: AttentionRow, state: BoardTaskState): AttentionRow {
    const task = row.task ?? (row.session && sourceTasks.get(row.session.id));
    const linkedIds = [
      ...(task?.["omnigent.ai:sourceDisplay"]?.sessions ?? []).map((session) => session.id),
      ...(task?.["omnigent.ai:workedBy"] ?? []).map((work) => work.session),
    ];
    linkedIds.reverse();
    if (row.session) linkedIds.unshift(row.session.id);
    let continuation: BoardSession | undefined;
    let continuationLive = false;
    for (const id of linkedIds) {
      const candidate = nativeById.get(id);
      if (!candidate || supplied.get(id)?.status === "archived") continue;
      const liveness = boardSessionLiveness(candidate, nativeById);
      if (liveness === "live") {
        continuation = candidate;
        continuationLive = true;
        break;
      }
      if (liveness === "unknown") continuation ??= candidate;
    }
    const linkedSession = row.session ?? (continuation && supplied.get(continuation.id));
    const session = linkedSession && nativeById.get(linkedSession.id);
    const ancestors: string[] = [];
    const seen = new Set<string>();
    let cursor = linkedSession;
    while (cursor && !seen.has(cursor.id)) {
      seen.add(cursor.id);
      ancestors.unshift(cursor.title);
      const parent = cursor.parentId;
      cursor = parent ? supplied.get(parent) : undefined;
    }
    if (row.offeredTo && !seen.has(row.offeredTo)) {
      const offer = supplied.get(row.offeredTo);
      if (offer) ancestors.push(offer.title);
    }
    const parent =
      task &&
      tasks.find(
        (candidate) =>
          candidate["omnigent.ai:source"] === task["omnigent.ai:source"] &&
          task.relatedTo?.[candidate.uid]?.relation.parent,
      );
    if (parent?.title) ancestors.unshift(parent.title);
    const at = Date.parse(
      task?.["omnigent.ai:waiting"]?.since ?? linkedSession?.lastActivityAt ?? task?.updated ?? "",
    );
    return {
      ...row,
      native: session,
      continuation,
      continuationLive,
      group:
        task?.["omnigent.ai:sourceDisplay"]?.identity?.groupLabel ??
        task?.["omnigent.ai:group"]?.name,
      from:
        ancestors.length > 1 || (state === "waiting" && ancestors.length)
          ? ancestors.join(" → ")
          : undefined,
      at: Number.isFinite(at) ? at : undefined,
      state,
    };
  }
}

/** Earliest epoch-ms timestamp strictly after `now` where time-based attention output can change. */
export function nextAttentionDeadlineMs(
  tasks: BoardTask[],
  native: BoardSession[],
  watchedAttention: AttentionRowRecord[],
  now: number,
): number | null {
  let next: number | null = null;
  const consider = (at: number) => {
    if (Number.isFinite(at) && at > now && (next === null || at < next)) next = at;
  };
  for (const record of watchedAttention) {
    if (record.snooze_until) consider(record.snooze_until * 1000);
  }
  for (const session of native) {
    if (session.archived) continue;
    if (session.current_tool?.limitSeconds != null) {
      consider(
        Date.parse(session.current_tool.startedAt) + session.current_tool.limitSeconds * 1000,
      );
    }
    if (session.updated_at != null) {
      const updatedMs = session.updated_at * 1000;
      if (session.status === "running") consider(updatedMs + HOUR / 3);
      consider(updatedMs + DAY + 1);
      consider(updatedMs + HOUR / 3 + DAY + 1);
    }
    const ended = session.labels?.["omnigent.last_task_error_at"];
    if (ended) consider(Number(ended) * 1000 + DAY + 1);
    else if (session.ended_at != null) consider(session.ended_at * 1000 + DAY + 1);
  }
  for (const task of tasks) {
    const display = task["omnigent.ai:sourceDisplay"];
    for (const session of display?.sessions ?? []) {
      if (session.status === "archived") continue;
      if (session.tool?.limitSeconds != null) {
        consider(Date.parse(session.tool.startedAt) + session.tool.limitSeconds * 1000);
      }
      const lastAct = Date.parse(session.lastActivityAt);
      consider(lastAct + DAY + 1);
      consider(lastAct + HOUR / 3 + DAY + 1);
      if (session.endedAt) consider(Date.parse(session.endedAt) + DAY + 1);
    }
    if (isOpenTask(task)) {
      if (display?.state === "failed") {
        const failureTime = Math.max(
          Date.parse(task.progressUpdated ?? "") || 0,
          ...(display.events ?? [])
            .filter((event) => event.kind === "outcome" && event.outcome === "failed")
            .map((event) => Date.parse(event.at) || 0),
        );
        if (failureTime > 0) consider(failureTime + DAY + 1);
      }
    } else {
      const closedAt = Date.parse(
        task.progressUpdated ?? task["omnigent.ai:closedSeen"] ?? task.updated ?? "",
      );
      consider(closedAt + DAY + 1);
    }
  }
  return next;
}
