import { skipToken, useQuery } from "@tanstack/react-query";
import {
  isPollingBackoffStatus,
  RECOVERABLE_POLL_BACKOFF_MS,
  useAuthPollingRecovery,
} from "@/hooks/useAuthPollingPaused";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { ApiError } from "@/lib/sessionsApi";
import { isTempConvId } from "@/lib/tempConversationId";

export type WorktreeState =
  "none" | "clean" | "local" | "dirty" | "unknown" | "protected" | "shared" | "removed";

export interface WorktreeFile {
  path: string;
  status: string;
  kind?: "rebuildable" | "local" | "source";
}

export interface WorktreeOwnStatus {
  state: WorktreeState;
  reason: string | null;
  path: string | null;
  branch: string | null;
  merged: boolean | null;
  merge_target: string | null;
  files: WorktreeFile[];
}

export interface WorktreeAggregateStatus {
  state: WorktreeState;
  reason: string | null;
}

export interface WorktreeBlocker {
  session_id: string;
  title: string;
  state: WorktreeState;
  reason: string | null;
  active?: boolean;
}

export interface SessionWorktreeStatus {
  own: WorktreeOwnStatus;
  aggregate: WorktreeAggregateStatus;
  blockers: WorktreeBlocker[];
  session_count: number;
  worktrees?: ArchiveWorktreeEntry[];
}

export interface ArchiveWorktreeEntry extends WorktreeBlocker {
  path: string | null;
  kept: boolean;
}

const STATES: ReadonlySet<string> = new Set([
  "none",
  "clean",
  "local",
  "dirty",
  "unknown",
  "protected",
  "shared",
  "removed",
]);

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function state(value: unknown): value is WorktreeState {
  return typeof value === "string" && STATES.has(value);
}

function nullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function parseStatus(value: unknown): SessionWorktreeStatus {
  if (!record(value) || !record(value.own) || !record(value.aggregate)) {
    throw new Error("Invalid worktree status response");
  }
  const { own, aggregate, blockers, session_count, worktrees } = value;
  if (
    !state(own.state) ||
    !nullableString(own.reason) ||
    !nullableString(own.path) ||
    !nullableString(own.branch) ||
    !(own.merged === null || typeof own.merged === "boolean") ||
    !nullableString(own.merge_target) ||
    !Array.isArray(own.files) ||
    !own.files.every(
      (file) =>
        record(file) &&
        typeof file.path === "string" &&
        typeof file.status === "string" &&
        (file.kind === undefined ||
          file.kind === "rebuildable" ||
          file.kind === "local" ||
          file.kind === "source"),
    ) ||
    !state(aggregate.state) ||
    !nullableString(aggregate.reason) ||
    !Array.isArray(blockers) ||
    !blockers.every(
      (blocker) =>
        record(blocker) &&
        typeof blocker.session_id === "string" &&
        typeof blocker.title === "string" &&
        state(blocker.state) &&
        nullableString(blocker.reason) &&
        (blocker.active === undefined || typeof blocker.active === "boolean"),
    ) ||
    !Number.isSafeInteger(session_count) ||
    typeof session_count !== "number" ||
    session_count < 0 ||
    (worktrees !== undefined &&
      (!Array.isArray(worktrees) ||
        !worktrees.every(
          (entry) =>
            record(entry) &&
            typeof entry.session_id === "string" &&
            typeof entry.title === "string" &&
            state(entry.state) &&
            nullableString(entry.reason) &&
            nullableString(entry.path) &&
            typeof entry.kept === "boolean",
        )))
  ) {
    throw new Error("Invalid worktree status response");
  }
  return value as unknown as SessionWorktreeStatus;
}

/** An archive preflight can request a fresh read through the same validated route. */
export async function fetchSessionWorktreeStatus(
  id: string,
  refresh = false,
  signal?: AbortSignal,
): Promise<SessionWorktreeStatus> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8_000);
  const abort = () => controller.abort();
  if (signal?.aborted) controller.abort();
  signal?.addEventListener("abort", abort, { once: true });
  try {
    const url = `/v1/sessions/${encodeURIComponent(id)}/worktree-status${refresh ? "?refresh=true" : ""}`;
    const response = await authenticatedFetch(url, { signal: controller.signal });
    if (!response.ok) {
      throw new ApiError(
        `Worktree status fetch failed: HTTP ${response.status}`,
        response.status,
        null,
      );
    }
    return parseStatus(await response.json());
  } finally {
    clearTimeout(timeout);
    signal?.removeEventListener("abort", abort);
  }
}

/** Poll for views of one session (header, details, its sub-agents). */
export const WORKTREE_ACTIVE_POLL_MS = 25_000;
/** Poll for a mark on every list row: each read walks that row's sub-agent tree on its host. */
export const WORKTREE_LIST_POLL_MS = 5 * 60_000;

export function worktreeStatusQueryKey(sessionId: string | null | undefined) {
  const serverId = isTempConvId(sessionId) ? null : (sessionId ?? null);
  const server = getOmnigentServerIdentity() ?? "unidentified";
  const generation = getOmnigentHostGeneration();
  return ["session-worktree-status", server, generation, serverId] as const;
}

export function useWorktreeStatus(
  sessionId: string | null | undefined,
  options?: { enabled?: boolean; pollMs?: number; keepPreviousWhileFetching?: boolean },
) {
  const info = useServerInfo();
  const serverId = isTempConvId(sessionId) ? null : (sessionId ?? null);
  const supported =
    info !== "loading" && "worktree_status" in info && info.worktree_status === true;
  const enabled = supported && Boolean(serverId) && (options?.enabled ?? true);
  const queryKey = worktreeStatusQueryKey(sessionId);
  const authPaused = useAuthPollingRecovery(queryKey, enabled);
  const pollMs = options?.pollMs ?? WORKTREE_ACTIVE_POLL_MS;
  const keepPrevious = options?.keepPreviousWhileFetching === true;
  const query = useQuery({
    queryKey,
    queryFn:
      supported && serverId
        ? ({ signal }) => fetchSessionWorktreeStatus(serverId, false, signal)
        : skipToken,
    enabled,
    retry: false,
    staleTime: Math.max(30_000, pollMs),
    refetchInterval:
      enabled && !authPaused
        ? (current) =>
            isPollingBackoffStatus(current.state.error) ? RECOVERABLE_POLL_BACKOFF_MS : pollMs
        : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: !authPaused,
  });
  return {
    ...query,
    supported,
    // React Query retains previous data after a failed refetch. Safety callers
    // must never reuse a stale clean read; display-only marks may keep the last
    // successful state while a background refetch is in flight.
    data: enabled && !query.isError && (keepPrevious || !query.isFetching) ? query.data : undefined,
  };
}
