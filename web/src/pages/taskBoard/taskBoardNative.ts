import type { DisplayTool } from "./taskBoardDisplay";
import type { OverviewRecoveryRowDto } from "./taskBoardDigestApi";
import { useBoardCadence } from "./taskBoardPreferences";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueries, useQuery, useQueryClient, type Query } from "@tanstack/react-query";
import { resolveWebSocketUrl } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { isBlindApprovalParams } from "@/lib/inbox";
import { parseEvent } from "@/lib/sse";
import type { SessionUpdatesFrame } from "@/lib/sessionUpdatesSocket";
import { nullsToUndefined, type SessionListWireItem } from "@/lib/sessionListCache";
import type { SystemStatusView } from "@/hooks/useSystemStatus";
import type { UsageOverview } from "@/pages/usageBoard/usageBoardData";
import { readBoardJson } from "./taskBoardData";
import { useBoardReadScope } from "./taskBoardRead";

export type ReplyState = "needs_reply" | "done_for_review" | "background_running" | "unknown";

export type SessionLivenessState =
  | "archived"
  | "inbox"
  | "parent_wait"
  | "running"
  | "children"
  | "failed"
  | "background"
  | "keep_warm"
  | "timer"
  | "settling"
  | "stopped"
  | "offline";

export interface SessionLivenessBackground {
  processes?: number;
  shells?: number;
  agents?: number;
  unknown?: boolean;
  details_unavailable?: boolean;
}

interface SessionPlacement {
  id: string;
  host_id?: string | null;
  effective_host_id?: string | null;
  parent_session_id?: string | null;
}

interface HostObservation {
  hostId: string | undefined;
  runnerOnline: boolean | null | undefined;
  hostOnline: boolean | null | undefined;
}

export type BoardLiveness =
  | "archived"
  | "inbox"
  | "parent_wait"
  | "running"
  | "children"
  | "failed"
  | "background"
  | "keep_warm"
  | "timer"
  | "settling"
  | "stopped"
  | "offline";

export interface StoppedSessionTask {
  source: string;
  uid: string;
  key: string | null;
  title: string;
  waitingNote: string | null;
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
  recovery?: OverviewRecoveryRowDto;
  warm_state?: "warm" | "cold" | null;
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
  foreground_status?: string;
  permission_level?: number | null;
  owner?: string | null;
  statusFromFrame?: true;
  archived?: boolean;
  archived_at?: number | null;
  updated_at?: number;
  host_online?: boolean | null;
  runner_online?: boolean | null;
  hostObservation?: HostObservation;
  liveness?: BoardLiveness | null;
  livenessState?: SessionLivenessState | null;
  state?: string | null;
  idle_since?: number | null;
  next_wake_at?: number | null;
  possibly_stuck?: boolean;
  background?: {
    shells: number;
    async_calls: number;
    sub_agents: number;
    queued_inputs: number;
    unknown: boolean;
  };
  child_session_ids?: string[];
  linked_task?: StoppedSessionTask | null;
  viewer_last_seen?: number | null;
  viewer_unread?: boolean;
  agent_name?: string | null;
  created_at?: number;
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

export function isBlindRawPrompt(raw: Record<string, unknown>): boolean {
  const rawParams =
    typeof raw.params === "object" && raw.params !== null
      ? (raw.params as Record<string, unknown>)
      : undefined;
  return isBlindApprovalParams(rawParams);
}

function hasPromptDetails(session: BoardSession, snapshot: PromptSnapshot | undefined) {
  const visible = new Set(
    currentPromptEvents(session, snapshot)?.flatMap((raw) => {
      const event = parseEvent("response.elicitation_request", raw);
      return event?.type === "elicitation_request" &&
        (event.triage?.state !== "offered" || isBlindRawPrompt(raw))
        ? [event.elicitationId]
        : [];
    }),
  );
  return session.pending_approval_ids?.every((id) => visible.has(id));
}

const LIVENESS_WIRE_KEYS = new Set([
  "runner_online",
  "host_online",
  "liveness",
  "state",
  "idle_since",
  "next_wake_at",
  "possibly_stuck",
  "background",
]);

function valuesEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a == null && b == null) return true;
  if (a == null || b == null || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    return (
      Array.isArray(a) &&
      Array.isArray(b) &&
      a.length === b.length &&
      a.every((item, index) => valuesEqual(item, b[index]))
    );
  }
  const left = a as Record<string, unknown>;
  const right = b as Record<string, unknown>;
  const keys = new Set([...Object.keys(left), ...Object.keys(right)]);
  for (const key of keys) {
    if (!valuesEqual(left[key], right[key])) return false;
  }
  return true;
}

function sessionRowChanges(
  existing: BoardSession,
  incoming: Partial<BoardSession>,
): { changed: boolean; detailChanged: boolean } {
  const existingRecord = existing as unknown as Record<string, unknown>;
  let changed = false;
  let detailChanged = false;
  for (const [key, value] of Object.entries(incoming)) {
    if (!valuesEqual(existingRecord[key], value)) {
      changed = true;
      if (!LIVENESS_WIRE_KEYS.has(key)) {
        detailChanged = true;
        break;
      }
    }
  }
  return { changed, detailChanged };
}

/** Patch watched session rows in place from a WS snapshot/changed frame without re-listing. */
function mergeSessionFrameRows(
  rows: BoardSession[],
  items: SessionListWireItem[],
  activeIds: ReadonlySet<string>,
): {
  rows: BoardSession[];
  changedIds: string[];
  detailChangedIds: string[];
  activityChanged: boolean;
  archiveChanged: boolean;
  patchedById: Map<string, { updatedAt?: number; patch: Partial<BoardSession> }>;
  unlistedItems: SessionListWireItem[];
} {
  const byId = new Map<string, SessionListWireItem>();
  const unlistedItems: SessionListWireItem[] = [];
  for (const item of items) {
    if (!activeIds.has(item.id)) {
      unlistedItems.push(item);
      continue;
    }
    byId.set(item.id, item);
  }
  if (byId.size === 0) {
    return {
      rows,
      changedIds: [],
      detailChangedIds: [],
      activityChanged: false,
      archiveChanged: false,
      patchedById: new Map(),
      unlistedItems,
    };
  }
  const changedIds: string[] = [];
  const detailChangedIds: string[] = [];
  const patchedById = new Map<string, { updatedAt?: number; patch: Partial<BoardSession> }>();
  let nextRows: BoardSession[] | undefined;
  let activityChanged = false;
  let archiveChanged = false;
  for (let index = 0; index < rows.length; index++) {
    const existing = rows[index];
    const wire = byId.get(existing.id);
    if (!wire) continue;
    if (
      wire.updated_at != null &&
      existing.updated_at != null &&
      wire.updated_at < existing.updated_at
    )
      continue;
    const normalized = nullsToUndefined(wire) as Partial<BoardSession>;
    const { changed, detailChanged } = sessionRowChanges(existing, normalized);
    if (!changed) continue;
    nextRows ??= [...rows];
    const next = { ...existing, ...normalized };
    nextRows[index] = next;
    archiveChanged ||= Boolean(existing.archived) !== Boolean(next.archived);
    activityChanged ||=
      existing.liveness !== next.liveness ||
      existing.possibly_stuck !== next.possibly_stuck ||
      existing.host_online !== next.host_online ||
      existing.project_id !== next.project_id;
    changedIds.push(existing.id);
    if (detailChanged) detailChangedIds.push(existing.id);
    patchedById.set(existing.id, {
      updatedAt: normalized.updated_at ?? existing.updated_at,
      patch: normalized,
    });
  }
  return {
    rows: nextRows ?? rows,
    changedIds,
    detailChangedIds,
    activityChanged,
    archiveChanged,
    patchedById,
    unlistedItems,
  };
}

interface FrameRowPatch {
  receivedAt: number;
  updatedAt?: number;
  patch: Partial<BoardSession>;
}

function applyNewerFramePatches(
  rows: BoardSession[],
  fetchStartedAt: number,
  patches: Map<string, FrameRowPatch>,
  oldestOtherInFlight: number | undefined,
): BoardSession[] {
  if (patches.size === 0) return rows;
  const canDrop = (receivedAt: number) =>
    oldestOtherInFlight === undefined || receivedAt < oldestOtherInFlight;
  return rows.map((row) => {
    const entry = patches.get(row.id);
    if (!entry) return row;
    if (row.updated_at != null && entry.updatedAt != null && row.updated_at > entry.updatedAt) {
      if (canDrop(entry.receivedAt)) patches.delete(row.id);
      return row;
    }
    if (
      entry.receivedAt >= fetchStartedAt &&
      (row.updated_at == null || entry.updatedAt == null || entry.updatedAt >= row.updated_at)
    ) {
      return { ...row, ...entry.patch };
    }
    if (canDrop(entry.receivedAt)) patches.delete(row.id);
    return row;
  });
}

function oldestOtherStart(activeStarts: ReadonlySet<number>, self: number): number | undefined {
  let oldest: number | undefined;
  for (const started of activeStarts) {
    if (started === self) continue;
    if (oldest === undefined || started < oldest) oldest = started;
  }
  return oldest;
}

function sessionDeltaWatermark(rows: BoardSession[] | undefined): number | undefined {
  let latest: number | undefined;
  for (const row of rows ?? []) {
    if (row.archived || row.updated_at == null) continue;
    if (latest === undefined || row.updated_at > latest) latest = row.updated_at;
  }
  return latest === undefined ? undefined : Math.max(0, Math.floor(latest) - 60);
}

async function readSessions(
  publish?: (rows: BoardSession[]) => void,
  updatedAfter?: number,
  updatedBefore?: number,
): Promise<BoardSession[]> {
  const rows: BoardSession[] = [];
  const params = new URLSearchParams({ kind: "any", limit: "200" });
  if (updatedAfter !== undefined) params.set("updated_after", String(updatedAfter));
  if (updatedBefore !== undefined) params.set("updated_before", String(updatedBefore));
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
  const readScope = useBoardReadScope();
  const activityRefresh = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(
    () => () => {
      clearTimeout(activityRefresh.current);
      activityRefresh.current = undefined;
    },
    [readScope],
  );
  const framePatchesRef = useRef(new Map<string, FrameRowPatch>());
  const pendingRemovedRef = useRef(new Map<string, number>());
  const reconciledRemovalsRef = useRef(new Map<string, number>());
  const pendingDiscoveryRef = useRef(new Map<string, { updatedAt?: number }>());
  const activeReadStartsRef = useRef(new Set<number>());
  const query = useQuery({
    queryKey: ["taskBoard", "sessions"],
    queryFn: async () => {
      const startedAt = performance.now();
      activeReadStartsRef.current.add(startedAt);
      try {
        const active = await readSessions((rows) => {
          if (!client.getQueryData(["taskBoard", "sessions"]))
            client.setQueryData(["taskBoard", "sessions"], { rows, startedAt });
        });
        const otherOldest = oldestOtherStart(activeReadStartsRef.current, startedAt);
        const combined = active.filter((row) => {
          const removedAt = Math.max(
            pendingRemovedRef.current.get(row.id) ?? -1,
            reconciledRemovalsRef.current.get(row.id) ?? -1,
          );
          return removedAt <= startedAt;
        });
        const rows = applyNewerFramePatches(
          combined,
          startedAt,
          framePatchesRef.current,
          otherOldest,
        );
        for (const [id, removedAt] of pendingRemovedRef.current) {
          if (removedAt <= startedAt) {
            pendingRemovedRef.current.delete(id);
            if (otherOldest !== undefined && otherOldest < removedAt) {
              reconciledRemovalsRef.current.set(id, removedAt);
            }
          }
        }
        return { rows, startedAt };
      } finally {
        activeReadStartsRef.current.delete(startedAt);
        if (activeReadStartsRef.current.size === 0) {
          reconciledRemovalsRef.current.clear();
        }
      }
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
  const [observations, setObservations] = useState<ReadonlyMap<string, HostObservation>>(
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
    function refreshActivity() {
      if (activityRefresh.current !== undefined) return;
      activityRefresh.current = setTimeout(() => {
        activityRefresh.current = undefined;
        void client.invalidateQueries({ queryKey: ["taskBoard", "overview"] });
      }, 250);
    }
    const pendingRemoved = pendingRemovedRef.current;
    const pendingDiscovery = pendingDiscoveryRef.current;
    let deltaRunning = false;
    let deltaAgain = false;

    const refetchMissingPrompts = () => {
      const sessions = client.getQueryData<{ rows: BoardSession[] }>(["taskBoard", "sessions"]);
      const byId = new Map(sessions?.rows.map((session) => [session.id, session]));
      return client.refetchQueries(
        {
          queryKey: ["taskBoard", "prompts"],
          type: "active",
          predicate: (promptQuery) => {
            const sessionId = String(promptQuery.queryKey[2]);
            const session = byId.get(sessionId);
            return (
              !!session &&
              !session.archived &&
              !!session.pending_approval_ids?.length &&
              promptQuery.queryKey[3] === session.pending_elicitation_key &&
              promptQuery.state.fetchStatus === "idle" &&
              !hasPromptDetails(session, client.getQueryData<PromptSnapshot>(promptQuery.queryKey))
            );
          },
        },
        { cancelRefetch: false },
      );
    };

    const syncSessionDelta = async () => {
      if (deltaRunning) {
        deltaAgain = true;
        return;
      }
      deltaRunning = true;
      try {
        do {
          deltaAgain = false;
          const cached = client.getQueryData<{ rows: BoardSession[]; startedAt: number }>([
            "taskBoard",
            "sessions",
          ]);
          const since = sessionDeltaWatermark(cached?.rows);
          const discoveries = [...pendingDiscovery.entries()];
          const olderWindows: { id: string; after: number; before: number }[] = [];
          let needsRecentDelta = pendingRemoved.size > 0 || discoveries.length === 0;
          for (const [id, info] of discoveries) {
            if (info.updatedAt != null && since != null && info.updatedAt < since) {
              const after = Math.max(0, Math.floor(info.updatedAt) - 1);
              olderWindows.push({ id, after, before: Math.floor(info.updatedAt) + 2 });
            } else {
              needsRecentDelta = true;
            }
          }
          const startedAt = performance.now();
          activeReadStartsRef.current.add(startedAt);
          const deltaById = new Map<string, BoardSession>();
          try {
            for (const target of olderWindows) {
              // eslint-disable-next-line no-await-in-loop
              const windowRows = await readSessions(undefined, target.after, target.before);
              let found = false;
              for (const row of windowRows) {
                deltaById.set(row.id, row);
                if (row.id === target.id) found = true;
              }
              if (!found) needsRecentDelta = true;
            }
            if (needsRecentDelta) {
              // eslint-disable-next-line no-await-in-loop
              const recentRows = await readSessions(undefined, since);
              for (const row of recentRows) deltaById.set(row.id, row);
            }
          } catch {
            activeReadStartsRef.current.delete(startedAt);
            if (activeReadStartsRef.current.size === 0) reconciledRemovalsRef.current.clear();
            continue;
          }
          if (stopped) {
            activeReadStartsRef.current.delete(startedAt);
            if (activeReadStartsRef.current.size === 0) reconciledRemovalsRef.current.clear();
            return;
          }
          const otherOldest = oldestOtherStart(activeReadStartsRef.current, startedAt);
          const reconciledRemoved = new Set<string>();
          const newerRemoved = new Set<string>();
          for (const [id, removedAt] of pendingRemoved) {
            if (removedAt <= startedAt) {
              reconciledRemoved.add(id);
              pendingRemoved.delete(id);
              if (otherOldest !== undefined && otherOldest < removedAt) {
                reconciledRemovalsRef.current.set(id, removedAt);
              }
            } else {
              newerRemoved.add(id);
            }
          }
          const deltaRows = applyNewerFramePatches(
            [...deltaById.values()].filter((row) => !newerRemoved.has(row.id)),
            startedAt,
            framePatchesRef.current,
            otherOldest,
          );
          const deltaIds = new Set(deltaRows.map((row) => row.id));
          const detailChangedIds: string[] = [];
          client.setQueryData<{ rows: BoardSession[]; startedAt: number }>(
            ["taskBoard", "sessions"],
            (previous) => {
              if (!previous) {
                for (const row of deltaRows) detailChangedIds.push(row.id);
                return { rows: deltaRows, startedAt };
              }
              const byId = new Map(
                previous.rows
                  .filter((row) => !reconciledRemoved.has(row.id) || deltaIds.has(row.id))
                  .map((row) => [row.id, row]),
              );
              for (const row of deltaRows) {
                const prior = byId.get(row.id);
                if (prior) {
                  if (
                    prior.updated_at != null &&
                    row.updated_at != null &&
                    row.updated_at < prior.updated_at
                  ) {
                    continue;
                  }
                  const { changed, detailChanged } = sessionRowChanges(prior, row);
                  if (!changed) continue;
                  if (detailChanged) detailChangedIds.push(row.id);
                } else {
                  detailChangedIds.push(row.id);
                }
                byId.set(row.id, row);
              }
              return { rows: [...byId.values()], startedAt };
            },
          );
          for (const [id, info] of discoveries) {
            if (pendingDiscovery.get(id) === info) pendingDiscovery.delete(id);
          }
          activeReadStartsRef.current.delete(startedAt);
          if (activeReadStartsRef.current.size === 0) reconciledRemovalsRef.current.clear();
          for (const id of detailChangedIds) {
            void client.invalidateQueries({ queryKey: ["taskBoard", "session", id] });
          }
          // eslint-disable-next-line no-await-in-loop
          await refetchMissingPrompts();
          if (stopped) return;
          if (pendingRemoved.size > 0 || pendingDiscovery.size > 0) deltaAgain = true;
        } while (deltaAgain);
      } finally {
        deltaRunning = false;
      }
    };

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
          const received = items.map((item): [string, HostObservation] => [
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
          if (frame.type === "removed") {
            for (const id of removed) {
              pendingRemoved.set(id, receivedAt);
              pendingDiscovery.delete(id);
              framePatchesRef.current.delete(id);
            }
            if (removed.length > 0) refreshActivity();
            void syncSessionDelta();
          } else if (Array.isArray(frame.items)) {
            let detailChangedIds: string[] = [];
            let unlistedItems: SessionListWireItem[] = [];
            let activityChanged = false;
            let archiveChanged = false;
            let patchedById = new Map<
              string,
              { updatedAt?: number; patch: Partial<BoardSession> }
            >();
            client.setQueryData<{ rows: BoardSession[]; startedAt: number }>(
              ["taskBoard", "sessions"],
              (previous) => {
                if (!previous) return previous;
                const merged = mergeSessionFrameRows(previous.rows, frame.items, activeIds);
                detailChangedIds = merged.detailChangedIds;
                unlistedItems = merged.unlistedItems;
                patchedById = merged.patchedById;
                activityChanged = merged.activityChanged;
                archiveChanged = merged.archiveChanged;
                return merged.rows === previous.rows
                  ? previous
                  : { ...previous, rows: merged.rows };
              },
            );
            for (const [id, entry] of patchedById) {
              pendingRemoved.delete(id);
              const prior = framePatchesRef.current.get(id);
              framePatchesRef.current.set(id, {
                receivedAt,
                updatedAt: entry.updatedAt ?? prior?.updatedAt,
                patch: prior ? { ...prior.patch, ...entry.patch } : entry.patch,
              });
            }
            for (const id of detailChangedIds) {
              void client.invalidateQueries({ queryKey: ["taskBoard", "session", id] });
            }
            if (
              frame.type === "changed" &&
              (activityChanged || archiveChanged || unlistedItems.length > 0)
            )
              refreshActivity();
            if (
              frame.type === "changed" &&
              (archiveChanged || unlistedItems.some((item) => item.archived))
            ) {
              void client.invalidateQueries({ queryKey: ["taskBoard", "archivedSessions"] });
            }
            void refetchMissingPrompts();
            if (unlistedItems.length > 0 && frame.type === "changed") {
              for (const item of unlistedItems) {
                if (item.archived) continue;
                pendingRemoved.delete(item.id);
                pendingDiscovery.set(item.id, {
                  updatedAt: item.updated_at,
                });
              }
              if (pendingDiscovery.size > 0) void syncSessionDelta();
            }
          } else {
            // Signal-only frame without items: fall back to list invalidation.
            void client
              .invalidateQueries({ queryKey: ["taskBoard", "sessions"] })
              .then(() => refetchMissingPrompts());
            void client.invalidateQueries({ queryKey: ["taskBoard", "session"] });
          }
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
    if (pendingRemoved.size > 0 || pendingDiscovery.size > 0) {
      void syncSessionDelta();
    }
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
        ? {
            ...current,
            hostObservation: observation,
            livenessState:
              typeof current.liveness === "string" ? current.liveness : current.livenessState,
          }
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
  const candidates = useMemo(
    () =>
      sessions.filter(
        (session) =>
          !session.archived &&
          session.status !== "archived" &&
          !!session.pending_approval_ids?.length &&
          !!session.pending_elicitation_key,
      ),
    [sessions],
  );
  const combine = useCallback(
    (results: { data?: PromptSnapshot; isPending: boolean; isError: boolean }[]) => ({
      snapshots: results.map((query) => query.data),
      loading: results.some((query) => query.isPending),
      failed: results.some((query) => query.isError),
    }),
    [],
  );
  const {
    snapshots: snapshotList,
    loading,
    failed,
  } = useQueries({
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
    combine,
  });
  const merged = useMemo(() => {
    const snapshots = new Map(
      candidates.map((session, index) => [session.id, snapshotList[index]]),
    );
    return sessions.map((session) => {
      const snapshot = snapshots.get(session.id);
      return {
        ...session,
        archived: session.archived || snapshot?.archived,
        pending_elicitations: currentPromptEvents(session, snapshot),
      };
    });
  }, [candidates, sessions, snapshotList]);
  return { sessions: merged, loading, failed };
}

export function boardSessionDetailKey(id: string, viewerScope: string) {
  return ["taskBoard", "session", id, viewerScope] as const;
}

export function useBoardSessionDetails(ids: string[], visibleIds = ids) {
  const cadence = useBoardCadence();
  const viewerScope = useBoardReadScope();
  const visible = new Set(visibleIds);
  return useQueries({
    queries: [...new Set(ids)].map((id) => ({
      queryKey: boardSessionDetailKey(id, viewerScope),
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
