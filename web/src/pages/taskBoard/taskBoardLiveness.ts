import { useEffect, useReducer } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import type { OverviewProgressResponse, OverviewRecoveryRowDto } from "./taskBoardDigestApi";
import type { BoardLiveness, BoardSession } from "./taskBoardNative";
import { readBoardJson, useBoardReadScope } from "./taskBoardRead";
import { authenticatedFetch, getCurrentUserId } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { useRestartOnStaleCursor } from "@/lib/staleCursor";

import { nativeCodingAgentForSubagentWrapper, WRAPPER_LABEL_KEY } from "@/lib/nativeCodingAgents";
import { isOwnerLevel } from "@/lib/permissionsApi";

const IDLE_HOLD_MS = 120_000;
const WAKE_WINDOW_SECONDS = 86_400;

export function sessionHoldDeadline(row: BoardSession): number | undefined {
  if (row.archived || row.liveness !== "settling" || row.idle_since == null) return;
  return row.idle_since * 1000 + IDLE_HOLD_MS;
}

export function sessionActivityState(
  row: BoardSession | undefined,
  now = Date.now(),
): BoardLiveness | undefined {
  if (!row) return;
  if (row.archived || row.status === "archived") return "archived";
  const hostOnline = row.hostObservation?.hostOnline ?? row.host_online;
  if (hostOnline === false) return "offline";
  if (!row.liveness && row.statusFromFrame && row.status === "running") return "running";
  if (
    (row.liveness === "settling" || row.liveness === "stopped") &&
    row.next_wake_at != null &&
    row.next_wake_at <= now / 1000 + WAKE_WINDOW_SECONDS
  )
    return "timer";
  const deadline = sessionHoldDeadline(row);
  return deadline !== undefined && deadline <= now ? "stopped" : (row.liveness ?? undefined);
}

export function isStoppedState(state: BoardLiveness | undefined): boolean {
  return state === "stopped" || state === "failed";
}

export function isMovingState(state: BoardLiveness | undefined): boolean {
  return (
    state === "running" ||
    state === "children" ||
    state === "background" ||
    state === "timer" ||
    state === "settling" ||
    state === "parent_wait"
  );
}

/** Wake once at the first visible idle deadline, then arm the next one. */
export function useSessionHoldClock(rows: BoardSession[], enabled: boolean) {
  const [tick, advance] = useReducer((value: number) => value + 1, 0);
  const now = Date.now();
  let deadline = Infinity;
  if (enabled) {
    for (const row of rows) {
      const candidate = sessionHoldDeadline(row);
      if (candidate !== undefined && candidate > now) deadline = Math.min(deadline, candidate);
    }
  }
  useEffect(() => {
    if (!Number.isFinite(deadline)) return;
    const timer = setTimeout(advance, Math.max(1, Math.min(deadline - Date.now(), 2_147_483_647)));
    return () => clearTimeout(timer);
  }, [deadline, tick]);
  return now;
}

export function recoverySession(row: OverviewRecoveryRowDto): BoardSession {
  const failed = row.reason_code === "session_failed";
  return {
    id: row.session_id,
    title: row.session_title ?? row.title,
    agent_id: row.agent_id,
    host_id: row.host_id,
    project_id: row.project_key,
    updated_at: row.session_updated_at,
    idle_since: row.idle_since,
    status: failed ? "failed" : "idle",
    liveness: row.liveness ?? (failed ? "failed" : "stopped"),
    warm_state: row.warm_state,
    recovery: row,
    linked_task:
      row.source && row.uid
        ? {
            source: row.source,
            uid: row.uid,
            key: row.task_key ?? null,
            title: row.title,
            waitingNote: row.waiting_note,
          }
        : null,
  };
}

interface StoppedPage {
  items: BoardSession[];
  next_cursor?: string | null;
  total?: number;
}

export function useStoppedSessions(enabled: boolean, digest: boolean) {
  const scope = useBoardReadScope();
  return useInfiniteQuery({
    queryKey: ["taskBoard", "stoppedSessions", scope, digest],
    enabled,
    initialPageParam: undefined as string | undefined,
    staleTime: 60_000,
    refetchInterval: () => 60_000,
    refetchOnWindowFocus: false,
    retry: false,
    queryFn: async ({ signal, pageParam }): Promise<StoppedPage> => {
      if (digest) {
        const params = new URLSearchParams({ filter: "stopped", page_size: "50" });
        if (pageParam) params.set("cursor", pageParam);
        const page = await readBoardJson<OverviewProgressResponse>(
          `/v1/me/tasks/progress/overview?${params}`,
          signal,
        );
        return {
          items: page.rows.flatMap((row) =>
            row.kind === "session_recovery" && row.category ? [recoverySession(row)] : [],
          ),
          next_cursor: page.next_cursor,
          total: page.filter_counts.stopped,
        };
      }
      const params = new URLSearchParams({
        liveness: "stopped",
        limit: "50",
        top_level_only: "true",
      });
      if (pageParam) params.set("cursor", pageParam);
      return readBoardJson<StoppedPage>(`/v1/me/sessions?${params}`, signal);
    },
    getNextPageParam: (page: StoppedPage) => page.next_cursor ?? undefined,
  });
}

export function visibleStoppedSession(row: BoardSession, now: number) {
  return (
    !row.parent_session_id &&
    !row.labels?.["omnigent.succeeded_by"] &&
    (isStoppedState(sessionActivityState(row, now)) ||
      (row.recovery?.liveness === "background" &&
        sessionActivityState(row, now) === "background")) &&
    !row.labels?.["omnigent.side_chat"] &&
    !row.labels?.["omnigent.acp.subagent_id"] &&
    !nativeCodingAgentForSubagentWrapper(row.labels?.[WRAPPER_LABEL_KEY])
  );
}

export function splitStoppedSessions(
  rows: BoardSession[],
  now: number,
  viewer = getCurrentUserId(),
  updates: BoardSession[] = [],
) {
  const attention: BoardSession[] = [];
  const history: BoardSession[] = [];
  const unique = new Map(rows.map((row) => [row.id, row]));
  for (const latest of updates) {
    const previous = unique.get(latest.id);
    if (previous && (latest.updated_at ?? 0) < (previous.updated_at ?? 0)) continue;
    if (!previous) continue;
    unique.set(latest.id, {
      ...previous,
      ...latest,
      liveness: sessionActivityState(latest, now) ?? previous?.liveness,
      linked_task: previous?.linked_task ?? latest.linked_task,
      last_message_preview: latest.last_message_preview ?? previous?.last_message_preview,
    });
  }
  for (const row of unique.values()) {
    if (
      !isOwnerLevel(row.permission_level ?? null) ||
      (row.owner != null && viewer != null && row.owner !== viewer) ||
      !visibleStoppedSession(row, now)
    )
      continue;
    const failed = row.liveness === "failed" || row.status === "failed";
    const labels = row.labels;
    const actionable =
      row.recovery ||
      failed ||
      row.linked_task ||
      labels?.["omnigent.run_interrupted_at"] ||
      labels?.["omnigent.quota_stopped_at"] ||
      /^[0-9a-f]{32}$/i.test(labels?.["omnigent.interrupted_turn.recovery_id"] ?? "") ||
      Number(labels?.["omnigent.open_user_terminals"]) > 0;
    (actionable ? attention : history).push(row);
  }
  return { attention, history };
}

export function useArchivedBoardSessions(enabled: boolean, search: string, host: string) {
  const scope = useBoardReadScope();
  const key = ["taskBoard", "archivedSessions", scope, search.trim(), host];
  useRestartOnStaleCursor(key);
  return useInfiniteQuery({
    queryKey: key,
    enabled,
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ signal, pageParam }) => {
      const params = new URLSearchParams({
        kind: "any",
        limit: "20",
        visibility: "archived",
        archived_only: "true",
        sort_by: "archived_at",
        order: "desc",
      });
      if (search.trim()) params.set("search_query", search.trim());
      if (host) params.set("host_id", host);
      if (pageParam) params.set("after", pageParam);
      const response = await authenticatedFetch(`/v1/sessions?${params}`, { signal });
      if (!response.ok) throw await apiErrorFromResponse(response);
      return response.json() as Promise<{
        data: BoardSession[];
        has_more: boolean;
        last_id: string | null;
      }>;
    },
    getNextPageParam: (page) => (page.has_more ? (page.last_id ?? undefined) : undefined),
    retry: false,
    refetchOnWindowFocus: false,
  });
}
