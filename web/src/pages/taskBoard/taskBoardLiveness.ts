import { useEffect, useReducer, useRef } from "react";
import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import type { BoardLiveness, BoardSession } from "./taskBoardNative";
import { readBoardJson, useBoardReadScope } from "./taskBoardRead";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { useRestartOnStaleCursor } from "@/lib/staleCursor";

export const STOPPED_QUERY_KEY = ["taskBoard", "stoppedSessions"] as const;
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

interface StoppedPage {
  items: BoardSession[];
  next_cursor?: string | null;
}

/** The list piggybacks on Overview's existing refresh and relevant session deltas. */
export function useStoppedSessions(enabled: boolean, overviewReadAt: number) {
  const scope = useBoardReadScope();
  const client = useQueryClient();
  const query = useInfiniteQuery({
    queryKey: [...STOPPED_QUERY_KEY, scope],
    enabled,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    retry: false,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ signal, pageParam }) => {
      const params = new URLSearchParams({ liveness: "stopped", limit: "50" });
      if (pageParam) params.set("cursor", pageParam);
      return readBoardJson<StoppedPage>(`/v1/me/sessions?${params}`, signal);
    },
    getNextPageParam: (page) => page.next_cursor ?? undefined,
  });
  const latestRead = useRef(overviewReadAt);
  useEffect(() => {
    const previous = latestRead.current;
    latestRead.current = overviewReadAt;
    if (previous !== 0 && overviewReadAt !== previous) {
      void client.invalidateQueries({ queryKey: [...STOPPED_QUERY_KEY, scope] });
    }
  }, [client, overviewReadAt, scope]);
  return query;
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
