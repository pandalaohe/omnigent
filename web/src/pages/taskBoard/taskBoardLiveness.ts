import { useEffect, useReducer } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import type { BoardLiveness, BoardSession } from "./taskBoardNative";
import { readBoardJson, useBoardReadScope } from "./taskBoardRead";
import { authenticatedFetch, getCurrentUserId } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { useRestartOnStaleCursor } from "@/lib/staleCursor";

import { hasSeenSince, isConversationUnread } from "@/hooks/useUnseenConversations";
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

// The owner-scoped list includes children with only a root grant and linked task context.
export function useStoppedSessions(enabled: boolean) {
  const scope = useBoardReadScope();
  return useQuery({
    queryKey: ["taskBoard", "stoppedSessions", scope],
    enabled,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    retry: false,
    queryFn: async ({ signal }) => {
      const params = new URLSearchParams({ liveness: "stopped", limit: "50" });
      const cursors = new Set<string>();
      const items: BoardSession[] = [];
      for (;;) {
        // eslint-disable-next-line no-await-in-loop
        const page = await readBoardJson<{ items: BoardSession[]; next_cursor?: string | null }>(
          `/v1/me/sessions?${params}`,
          signal,
        );
        items.push(...page.items);
        const cursor = page.next_cursor;
        if (!cursor) return items;
        if (cursors.has(cursor)) throw new Error("Repeated stopped session cursor");
        cursors.add(cursor);
        params.set("cursor", cursor);
      }
    },
  });
}

export function visibleStoppedSession(row: BoardSession, now: number) {
  return (
    isStoppedState(sessionActivityState(row, now)) &&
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
    if (!previous && !visibleStoppedSession(latest, now)) continue;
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
    const at = row.updated_at;
    // Missing read state is not evidence that a failure was acknowledged.
    const unhandled =
      failed &&
      (at == null ||
        isConversationUnread(row.id, at, row.status, {
          lastSeen: row.viewer_last_seen ?? null,
          unread: row.viewer_unread ?? null,
        }) ||
        (!hasSeenSince(row.id, at) && (row.viewer_last_seen == null || row.viewer_last_seen < at)));
    const reply =
      row.reply_state === "needs_reply" &&
      !row.parent_session_id &&
      row.status === "idle" &&
      !row.pending_elicitations_count &&
      !row.pending_approval_ids?.length;
    (unhandled || reply ? attention : history).push(row);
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
