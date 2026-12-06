import type { DisplayTool } from "./taskBoardDisplay";
import { useBoardCadence } from "./taskBoardPreferences";
import { useEffect, useMemo, useRef, useState } from "react";
import { useQueries, useQuery, useQueryClient, type Query } from "@tanstack/react-query";
import { resolveWebSocketUrl } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { parseEvent } from "@/lib/sse";
import type { SessionUpdatesFrame } from "@/lib/sessionUpdatesSocket";
import type { SystemStatusView } from "@/hooks/useSystemStatus";
import type { UsageOverview } from "@/pages/usageBoard/usageBoardData";
import type { UsageActivity } from "@/pages/usageBoard/usageActivityData";
import { usageRangeQuery } from "@/pages/usageBoard/UsageRangeControl";
import { readBoardJson } from "./taskBoardData";

export type ReplyState = "needs_reply" | "done_for_review" | "background_running" | "unknown";

interface SessionPlacement {
  id: string;
  host_id?: string | null;
  effective_host_id?: string | null;
  parent_session_id?: string | null;
}

interface LivenessObservation {
  hostId: string | undefined;
  runnerOnline: boolean | null | undefined;
  hostOnline: boolean | null | undefined;
}

type SessionFrameState = { receivedAt: number } & (
  | { removed: true }
  | { removed?: false; updatedAt?: number; status: string; replyState?: ReplyState | null }
);

/** Find the nearest host binding in the same snapshot as the session. */
export function sessionHostId(
  session: SessionPlacement,
  rows: ReadonlyMap<string, SessionPlacement>,
) {
  const seen = new Set<string>();
  let current: SessionPlacement | undefined = session;
  while (current && !seen.has(current.id)) {
    const host = current.effective_host_id ?? current.host_id;
    if (host) return host;
    seen.add(current.id);
    current = current.parent_session_id ? rows.get(current.parent_session_id) : undefined;
  }
  return undefined;
}

export interface BoardSession extends SessionPlacement {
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
  title?: string | null;
  status: string;
  statusFromFrame?: true;
  archived?: boolean;
  archived_at?: number | null;
  updated_at?: number;
  host_online?: boolean | null;
  runner_online?: boolean | null;
  liveness?: LivenessObservation;
  project_id?: string | null;
  reply_state?: ReplyState | null;
  workspace?: string | null;
  git_branch?: string | null;
  pending_elicitations_count?: number;
  pending_approval_ids?: string[];
  pending_elicitation_key?: string;
  pending_elicitations?: Record<string, unknown>[];
  total_cost_usd?: number;
  todos?: { content: string; status: string; activeForm?: string }[];
}
export interface BoardSchedule {
  id: string;
  name: string;
  next_run_at?: string | null;
  state: string;
}

type PromptSnapshot = Pick<
  BoardSession,
  "pending_elicitations" | "pending_elicitation_key" | "archived"
>;

function currentPromptEvents(session: BoardSession, snapshot: PromptSnapshot | undefined) {
  return session.pending_elicitation_key &&
    session.pending_elicitation_key === snapshot?.pending_elicitation_key
    ? snapshot.pending_elicitations
    : undefined;
}

function hasPromptDetails(session: BoardSession, snapshot: PromptSnapshot | undefined) {
  const visible = new Set(
    currentPromptEvents(session, snapshot)?.flatMap((raw) => {
      const event = parseEvent("response.elicitation_request", raw);
      return event?.type === "elicitation_request" && event.triage?.state !== "offered"
        ? [event.elicitationId]
        : [];
    }),
  );
  return session.pending_approval_ids?.every((id) => visible.has(id));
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
      const startedAt = performance.now();
      const [active, archived] = await Promise.all([
        readSessions(false, (rows) => {
          if (!client.getQueryData(["taskBoard", "sessions"]))
            client.setQueryData(["taskBoard", "sessions"], { rows, startedAt });
        }),
        readSessions(true),
      ]);
      const rows = [...new Map([...active, ...archived].map((row) => [row.id, row])).values()];
      return { rows, startedAt };
    },
    refetchInterval: cadence,
    refetchOnWindowFocus: true,
    retry: false,
  });
  const ids = JSON.stringify(
    (query.data?.rows ?? [])
      .filter((row) => !row.archived)
      .map((row) => row.id)
      .sort(),
  );
  const [observations, setObservations] = useState<ReadonlyMap<string, LivenessObservation>>(
    () => new Map(),
  );
  const [frameStates, setFrameStates] = useState<ReadonlyMap<string, SessionFrameState>>(
    () => new Map(),
  );
  useEffect(() => {
    setObservations(new Map());
    if (ids === "[]" || typeof WebSocket === "undefined") return;
    const activeIds = new Set<string>(JSON.parse(ids));
    let socket: WebSocket | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    const connect = () => {
      const placements = new Map<string, SessionPlacement>();
      const connection = new WebSocket(resolveWebSocketUrl("/v1/sessions/updates"));
      socket = connection;
      connection.onopen = () =>
        connection.send(JSON.stringify({ type: "watch", session_ids: JSON.parse(ids) }));
      connection.onmessage = (event) => {
        if (stopped || socket !== connection) return;
        let frame: SessionUpdatesFrame;
        try {
          frame = JSON.parse(String(event.data));
        } catch {
          return;
        }
        if (frame?.type === "snapshot" || frame?.type === "changed" || frame?.type === "removed") {
          if (frame.type === "snapshot") placements.clear();
          const items =
            frame.type === "removed"
              ? []
              : (frame.items ?? []).filter(({ id }) => activeIds.has(id));
          const removed =
            frame.type === "removed" ? (frame.ids ?? []).filter((id) => activeIds.has(id)) : [];
          const receivedAt = performance.now();
          setFrameStates((previous) => {
            const next = new Map(previous);
            for (const id of removed) next.set(id, { receivedAt, removed: true });
            for (const item of items) {
              const { status, updated_at, reply_state } = item as typeof item &
                Pick<BoardSession, "reply_state">;
              const prior = next.get(item.id);
              if (
                !status ||
                prior?.removed ||
                (prior?.updatedAt != null && updated_at != null && prior.updatedAt > updated_at)
              )
                continue;
              next.set(item.id, {
                receivedAt,
                updatedAt: updated_at,
                status,
                replyState: reply_state,
              });
            }
            return next;
          });
          for (const id of removed) placements.delete(id);
          for (const item of items) placements.set(item.id, item);
          const received = items.map((item): [string, LivenessObservation] => [
            item.id,
            {
              hostId: sessionHostId(item, placements),
              runnerOnline: item.runner_online,
              hostOnline: item.host_online,
            },
          ]);
          setObservations((previous) => {
            const next = frame.type === "snapshot" ? new Map() : new Map(previous);
            for (const id of removed) next.delete(id);
            for (const [id, observation] of received) next.set(id, observation);
            return next;
          });
          void client.invalidateQueries({ queryKey: ["taskBoard", "sessions"] }).then(() => {
            const sessions = client.getQueryData<{ rows: BoardSession[] }>([
              "taskBoard",
              "sessions",
            ]);
            const byId = new Map(sessions?.rows.map((session) => [session.id, session]));
            return client.refetchQueries(
              {
                queryKey: ["taskBoard", "prompts"],
                type: "active",
                predicate: (promptQuery) => {
                  const session = byId.get(String(promptQuery.queryKey[2]));
                  return (
                    !!session &&
                    !session.archived &&
                    !!session.pending_approval_ids?.length &&
                    promptQuery.queryKey[3] === session.pending_elicitation_key &&
                    promptQuery.state.fetchStatus === "idle" &&
                    !hasPromptDetails(
                      session,
                      client.getQueryData<PromptSnapshot>(promptQuery.queryKey),
                    )
                  );
                },
              },
              { cancelRefetch: false },
            );
          });
          void client.invalidateQueries({ queryKey: ["taskBoard", "session"] });
        }
      };
      connection.onclose = () => {
        if (stopped) return;
        socket = undefined;
        setObservations(new Map());
        timer = setTimeout(connect, 5000);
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
  const currentHosts = useMemo(() => {
    const rows = new Map(query.data?.rows.map((session) => [session.id, session]));
    return new Map([...rows.values()].map((session) => [session.id, sessionHostId(session, rows)]));
  }, [query.data]);
  const previousHosts = useRef(currentHosts);
  useEffect(() => {
    const previous = previousHosts.current;
    previousHosts.current = currentHosts;
    setObservations((recorded) => {
      const invalid = [...recorded].filter(
        ([id, { hostId }]) =>
          previous.has(id) &&
          previous.get(id) !== currentHosts.get(id) &&
          hostId !== currentHosts.get(id),
      );
      if (!invalid.length) return recorded;
      const next = new Map(recorded);
      for (const [id] of invalid) next.delete(id);
      return next;
    });
  }, [currentHosts]);
  useEffect(() => {
    const list = query.data;
    if (!list) return;
    setFrameStates((previous) => {
      const next = new Map<string, SessionFrameState>();
      for (const session of list.rows) {
        const frame = previous.get(session.id);
        if (frame && !session.archived && isNewerFrame(frame, session, list.startedAt))
          next.set(session.id, frame);
      }
      return next.size === previous.size ? previous : next;
    });
  }, [query.data]);
  const data = useMemo(() => {
    const list = query.data;
    return list?.rows.map((session) => {
      if (session.archived) return session;
      const observation = observations.get(session.id);
      const frame = frameStates.get(session.id);
      let current = session;
      if (frame && isNewerFrame(frame, session, list.startedAt))
        current = frame.removed
          ? { ...session, reply_state: undefined }
          : {
              ...session,
              status: frame.status,
              statusFromFrame: true,
              updated_at: frame.updatedAt ?? session.updated_at,
              reply_state: frame.replyState,
            };
      return observation && observation.hostId === currentHosts.get(session.id)
        ? { ...current, liveness: observation }
        : current;
    });
  }, [currentHosts, frameStates, observations, query.data]);
  return { data, isError: query.isError, isPending: query.isPending, refetch: query.refetch };
}

function isNewerFrame(frame: SessionFrameState, session: BoardSession, listStartedAt: number) {
  if (
    !frame.removed &&
    frame.updatedAt != null &&
    session.updated_at != null &&
    frame.updatedAt !== session.updated_at
  )
    return frame.updatedAt > session.updated_at;
  // A turn can clear the tier without moving updated_at. A list already in
  // flight when the frame arrived can still carry the previous tier.
  return frame.receivedAt >= listStartedAt;
}

/** Read the same pending events as the Inbox, without transcript or usage. */
export function useBoardPromptSessions(sessions: BoardSession[]) {
  const cadence = useBoardCadence();
  const candidates = sessions.filter(
    (session) =>
      !session.archived &&
      session.status !== "archived" &&
      !!session.pending_approval_ids?.length &&
      !!session.pending_elicitation_key,
  );
  const queries = useQueries({
    queries: candidates.map((session) => ({
      queryKey: ["taskBoard", "prompts", session.id, session.pending_elicitation_key],
      queryFn: () => {
        const params = new URLSearchParams({
          include_items: "false",
          include_usage: "false",
          include_liveness: "false",
          include_live_status: "false",
        });
        for (const id of session.pending_approval_ids ?? []) params.append("pending_prompt_id", id);
        return readBoardJson<PromptSnapshot>(
          `/v1/sessions/${encodeURIComponent(session.id)}?${params}`,
        );
      },
      staleTime: Infinity,
      refetchInterval: (query: Query<PromptSnapshot>) =>
        hasPromptDetails(session, query.state.data) ? false : cadence(),
      retry: false,
    })),
  });
  const snapshots = new Map(candidates.map((session, index) => [session.id, queries[index].data]));
  return {
    sessions: sessions.map((session) => {
      const snapshot = snapshots.get(session.id);
      return {
        ...session,
        archived: session.archived || snapshot?.archived,
        pending_elicitations: currentPromptEvents(session, snapshot),
      };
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
