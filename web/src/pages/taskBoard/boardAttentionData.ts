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
  const seenPrompts = new Set<string>();
  for (const row of native) {
    const session = supplied.get(row.id)!;
    if (session.status === "archived") continue;
    const actionable = row.pending_approval_ids && new Set(row.pending_approval_ids);
    for (const raw of row.pending_elicitations ?? []) {
      const event = parseEvent("response.elicitation_request", raw);
      if (
        event?.type !== "elicitation_request" ||
        event.triage?.state === "offered" ||
        (actionable && !actionable.has(event.elicitationId)) ||
        seenPrompts.has(event.elicitationId)
      )
        continue;
      const origin = supplied.get(event.targetSessionId ?? row.id);
      if (origin?.status === "archived") continue;
      seenPrompts.add(event.elicitationId);
      const target = origin && nativeById.has(origin.id) ? origin : session;
      waiting.push({
        id: event.elicitationId,
        text: event.message || t("session.waiting"),
        caption: [target.title, target.host].filter(Boolean).join(" · "),
        session: target,
      });
    }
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
      if (
        session.nativeStatus === "failed" &&
        isRecent(Date.parse(session.endedAt ?? session.lastActivityAt))
      )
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
    if (
      display?.state === "failed" &&
      isRecent(Date.parse(task.progressUpdated ?? display.lastActivity ?? task.updated ?? ""))
    )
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
