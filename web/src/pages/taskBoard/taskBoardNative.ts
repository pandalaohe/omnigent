import type { DisplayTool } from "./taskBoardDisplay";
import { useBoardCadence } from "./taskBoardPreferences";
import { useEffect, useRef } from "react";
import { useQueries, useQuery, useQueryClient, type Query } from "@tanstack/react-query";
import { resolveWebSocketUrl } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { parseEvent } from "@/lib/sse";
import type { SystemStatusView } from "@/hooks/useSystemStatus";
import type { UsageOverview } from "@/pages/usageBoard/usageBoardData";
import type { UsageActivity } from "@/pages/usageBoard/usageActivityData";
import { usageRangeQuery } from "@/pages/usageBoard/UsageRangeControl";
import { readBoardJson } from "./taskBoardData";

export interface BoardSession {
  agent_id?: string | null;
  reported_model?: string | null;
  last_message_preview?: string | null;
  running_since?: number;
  running_seconds?: number;
  idle_seconds?: number;
  ended_at?: number;
  labels?: Record<string, string>;
  current_tool?: DisplayTool;
  questions?: { id: string; text: string }[];
  need?: string;
  id: string;
  title?: string | null;
  status: string;
  parent_session_id?: string | null;
  archived?: boolean;
  archived_at?: number | null;
  updated_at?: number;
  host_id?: string | null;
  host_online?: boolean | null;
  workspace?: string | null;
  git_branch?: string | null;
  pending_elicitations_count?: number;
  pending_approval_ids?: string[];
  pending_elicitation_key?: string;
  pending_elicitations?: Record<string, unknown>[];
  previous_pending_elicitations?: Record<string, unknown>[];
  total_cost_usd?: number;
  todos?: { content: string; status: string; activeForm?: string }[];
}
export interface BoardSchedule {
  id: string;
  name: string;
  next_run_at?: string | null;
  state: string;
}

async function readSessions(
  archived: boolean,
  publish?: (rows: BoardSession[]) => void,
): Promise<BoardSession[]> {
  const rows: BoardSession[] = [];
  const params = new URLSearchParams({ kind: "any", limit: "200" });
  if (archived) {
    params.set("archived_only", "true");
    params.set("updated_after", String(Math.floor(Date.now() / 1000) - 72 * 3600));
  }
  const seen = new Set<string>();
  for (;;) {
    // eslint-disable-next-line no-await-in-loop
    const page = await readBoardJson<{
      data: BoardSession[];
      has_more: boolean;
      last_id: string | null;
    }>(`/v1/sessions?${params}`);
    rows.push(...page.data);
    publish?.([...rows]);
    if (!page.has_more) break;
    if (!page.last_id || seen.has(page.last_id)) throw new Error("Repeated session cursor");
    seen.add(page.last_id);
    params.set("after", page.last_id);
  }
  return rows;
}

export function useBoardSessions() {
  const cadence = useBoardCadence();
  const client = useQueryClient();
  const query = useQuery({
    queryKey: ["taskBoard", "sessions"],
    queryFn: async () => {
      const [active, archived] = await Promise.all([
        readSessions(false, (rows) => {
          if (!client.getQueryData(["taskBoard", "sessions"]))
            client.setQueryData(["taskBoard", "sessions"], rows);
        }),
        readSessions(true),
      ]);
      return [...new Map([...active, ...archived].map((row) => [row.id, row])).values()];
    },
    refetchInterval: cadence,
    refetchOnWindowFocus: true,
    retry: false,
  });
  const ids = JSON.stringify(
    (query.data ?? [])
      .filter((row) => !row.archived)
      .map((row) => row.id)
      .sort(),
  );
  useEffect(() => {
    if (ids === "[]" || typeof WebSocket === "undefined") return;
    let socket: WebSocket | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    const connect = () => {
      socket = new WebSocket(resolveWebSocketUrl("/v1/sessions/updates"));
      socket.onopen = () =>
        socket?.send(JSON.stringify({ type: "watch", session_ids: JSON.parse(ids) }));
      socket.onmessage = (event) => {
        let frame: { type?: string };
        try {
          frame = JSON.parse(String(event.data));
        } catch {
          return;
        }
        if (["snapshot", "changed", "removed"].includes(frame.type ?? "")) {
          void client.invalidateQueries({ queryKey: ["taskBoard", "sessions"] });
          void client.invalidateQueries({ queryKey: ["taskBoard", "session"] });
        }
      };
      socket.onclose = () => {
        if (!stopped) timer = setTimeout(connect, 5000);
      };
    };
    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      if (socket) {
        socket.onclose = null;
        socket.close();
      }
    };
  }, [client, ids]);
  return query;
}

/** Read the same pending events as the Inbox, without transcript or usage. */
export function useBoardPromptSessions(sessions: BoardSession[]) {
  type PromptSnapshot = Pick<BoardSession, "pending_elicitations" | "archived">;
  const cadence = useBoardCadence();
  const remembered = useRef(new Map<string, Record<string, unknown>[]>());
  const candidates = sessions.filter(
    (session) =>
      !session.archived &&
      session.status !== "archived" &&
      (!!session.pending_approval_ids?.length || (session.pending_elicitations_count ?? 0) > 0),
  );
  const queries = useQueries({
    queries: candidates.map((session) => ({
      queryKey: [
        "taskBoard",
        "prompts",
        session.id,
        session.pending_elicitation_key ??
          session.pending_approval_ids ??
          session.pending_elicitations_count,
      ],
      queryFn: () =>
        readBoardJson<PromptSnapshot>(
          `/v1/sessions/${encodeURIComponent(session.id)}?include_items=false&include_usage=false&include_liveness=false&include_live_status=false`,
        ),
      staleTime: Infinity,
      // Only a disagreeing or unavailable snapshot needs another read without a new revision.
      refetchInterval: (query: Query<PromptSnapshot>) => {
        const events = query.state.data?.pending_elicitations;
        const ids = session.pending_approval_ids;
        if (!events?.length) return cadence();
        if (ids == null) return cadence(); // Legacy count-only session rows.
        const visible = new Set(
          events.flatMap((raw) => {
            const event = parseEvent("response.elicitation_request", raw);
            return event?.type === "elicitation_request" && event.triage?.state !== "offered"
              ? [event.elicitationId]
              : [];
          }),
        );
        return ids.length !== visible.size || ids.some((id) => !visible.has(id))
          ? cadence()
          : false;
      },
      retry: false,
    })),
  });
  const snapshots = new Map(candidates.map((session, index) => [session.id, queries[index].data]));
  useEffect(() => {
    const previous = remembered.current;
    const next = new Map<string, Record<string, unknown>[]>();
    for (const session of candidates) {
      const snapshot = snapshots.get(session.id);
      if (snapshot?.archived) continue;
      const events = new Map<string, Record<string, unknown>>();
      for (const event of previous.get(session.id) ?? [])
        if (
          typeof event.elicitation_id === "string" &&
          session.pending_approval_ids?.includes(event.elicitation_id)
        )
          events.set(event.elicitation_id, event);
      for (const event of snapshot?.pending_elicitations ?? [])
        if (typeof event.elicitation_id === "string") events.set(event.elicitation_id, event);
      next.set(session.id, [...events.values()]);
    }
    remembered.current = next;
  });
  return {
    sessions: sessions.map((session) => {
      const snapshot = snapshots.get(session.id);
      const previous = remembered.current.get(session.id);
      return snapshot || previous
        ? { ...session, ...snapshot, previous_pending_elicitations: previous }
        : session;
    }),
    loading: queries.some((query) => query.isPending),
    failed: queries.some((query) => query.isError),
  };
}

export function useBoardSessionDetails(ids: string[], visibleIds = ids) {
  const cadence = useBoardCadence();
  const visible = new Set(visibleIds);
  return useQueries({
    queries: [...new Set(ids)].map((id) => ({
      queryKey: ["taskBoard", "session", id],
      enabled: visible.has(id),
      notifyOnChangeProps: ["data", "error", "status"],
      queryFn: () =>
        readBoardJson<BoardSession>(
          `/v1/sessions/${encodeURIComponent(id)}?include_preview=true&include_usage=true&include_items=false&include_liveness=false&refresh_state=false`,
        ),
      refetchInterval: cadence,
      staleTime: 30_000,
      retry: false,
    })),
  });
}

export function useBoardSilentSessions(sessions: BoardSession[]) {
  const cadence = useBoardCadence();
  const candidates = sessions.filter(
    (session) =>
      session.status === "running" &&
      !session.archived &&
      !(
        session.current_tool &&
        (session.current_tool.limitSeconds == null ||
          Date.now() / 1000 - Date.parse(session.current_tool.startedAt) / 1000 <
            session.current_tool.limitSeconds)
      ) &&
      session.updated_at &&
      Date.now() / 1000 - session.updated_at >= 1200,
  );
  const queries = useQueries({
    queries: candidates.map((session) => ({
      queryKey: ["taskBoard", "lastItem", session.id, session.updated_at],
      queryFn: () =>
        readBoardJson<{ data: { type: string; status?: string }[] }>(
          `/v1/sessions/${encodeURIComponent(session.id)}/items?order=desc&limit=1`,
        ),
      refetchInterval: cadence,
      staleTime: 30_000,
      retry: false,
    })),
  });
  return candidates.filter(
    (_, index) =>
      queries[index].isSuccess && queries[index].data?.data[0]?.type !== "function_call",
  );
}

export function useBoardSystem() {
  const cadence = useBoardCadence();
  return useQuery({
    queryKey: ["taskBoard", "system"],
    queryFn: () => readBoardJson<SystemStatusView>("/v1/system/status"),
    refetchInterval: cadence,
    retry: false,
  });
}
export function useBoardQuota() {
  const cadence = useBoardCadence();
  return useQuery({
    queryKey: ["taskBoard", "quota"],
    queryFn: async () => {
      const response = await authenticatedFetch("/v1/me/usage");
      if (response.status === 404) return null;
      if (!response.ok) throw new Error(`Quota read failed (${response.status})`);
      return response.json() as Promise<UsageOverview>;
    },
    refetchInterval: cadence,
    retry: false,
  });
}
export function useBoardSchedule() {
  const cadence = useBoardCadence();
  return useQuery({
    queryKey: ["taskBoard", "schedule"],
    queryFn: () => readBoardJson<{ scheduled_tasks: BoardSchedule[] }>("/v1/scheduled-tasks"),
    refetchInterval: cadence,
    retry: false,
  });
}

export function useBoardQuotaCosts(enabled: boolean) {
  const cadence = useBoardCadence();
  return useQuery({
    queryKey: ["taskBoard", "quotaCosts", new Date().toDateString()],
    queryFn: () =>
      readBoardJson<UsageActivity>(`/v1/me/usage/activity?${usageRangeQuery({ key: "today" })}`),
    enabled,
    refetchInterval: cadence,
    retry: false,
  });
}

/** Cycle-safe preorder; a missing parent keeps its child visible at the root. */
export function sessionTree(sessions: BoardSession[]): { session: BoardSession; depth: number }[] {
  const byId = new Map(sessions.map((session) => [session.id, session]));
  const children = new Map<string, BoardSession[]>();
  for (const session of sessions) {
    const parent = session.parent_session_id ?? "";
    children.set(parent, [...(children.get(parent) ?? []), session]);
  }
  const result: { session: BoardSession; depth: number }[] = [];
  const seen = new Set<string>();
  const visit = (session: BoardSession, depth: number) => {
    if (seen.has(session.id)) return;
    seen.add(session.id);
    result.push({ session, depth });
    for (const child of children.get(session.id) ?? []) visit(child, depth + 1);
  };
  for (const session of sessions) if (!byId.has(session.parent_session_id ?? "")) visit(session, 0);
  for (const session of sessions) visit(session, 0);
  return result;
}
