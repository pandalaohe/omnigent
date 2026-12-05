import type { BoardTask } from "./taskBoardData";
import { isOpenTask, taskIdentity } from "./taskBoardData";
import { parseEvent } from "@/lib/sse";
import { mergeDisplaySession, sessionObservation, type DisplaySession } from "./taskBoardDisplay";
import type { BoardSession } from "./taskBoardNative";
import { DAY, HOUR } from "./taskBoardRouteData";
import { t } from "./taskBoardText";

export interface AttentionRow {
  id: string;
  text: string;
  caption: string;
  session?: DisplaySession;
  task?: BoardTask;
  toolRunning?: boolean;
}
/** Source identity is explicit; native observations replace the runtime tuple as a unit. */
export function boardAttention(
  tasks: BoardTask[],
  native: BoardSession[],
  silent: Set<string>,
  now = Date.now(),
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
  const promptSession = (id: string) => {
    const session = supplied.get(id);
    const taskLinks = linked.get(id);
    return nativeById.has(id) &&
      session?.status !== "archived" &&
      (!taskLinks || taskLinks.some(isOpenTask))
      ? session
      : undefined;
  };
  const indexed = new Map<string, DisplaySession>();
  for (const row of native) {
    const session = promptSession(row.id);
    if (!session) continue;
    for (const id of row.pending_approval_ids ?? []) indexed.set(id, session);
  }
  const waitingById = new Map<string, AttentionRow>();
  const invalidOrigins = new Set<string>();
  const addPrompt = (id: string, text: string, session: DisplaySession) =>
    waitingById.set(id, {
      id,
      text,
      caption: [session.title, session.host].filter(Boolean).join(" · "),
      session,
    });
  for (const row of native) {
    if (supplied.get(row.id)?.status === "archived") continue;
    for (const [isCurrent, events] of [
      [true, row.pending_elicitations],
      [false, row.previous_pending_elicitations],
    ] as const) {
      for (const raw of events ?? []) {
        const event = parseEvent("response.elicitation_request", raw);
        if (event?.type !== "elicitation_request") continue;
        const id = event.elicitationId;
        const origin = promptSession(event.targetSessionId ?? row.id);
        if (!origin) {
          invalidOrigins.add(id);
          continue;
        }
        if (waitingById.has(id)) continue;
        if (!indexed.has(id) && (!isCurrent || event.triage?.state === "offered")) continue;
        addPrompt(id, event.message || t("session.waiting"), origin);
      }
    }
  }
  for (const [id, session] of indexed)
    if (!waitingById.has(id) && !invalidOrigins.has(id))
      addPrompt(id, t("session.waiting"), session);
  waiting.push(...waitingById.values());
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
  return {
    waiting,
    anomalies,
    running,
    idle: [...supplied.values()].filter((session) => session.status === "idle").length,
  };
}
