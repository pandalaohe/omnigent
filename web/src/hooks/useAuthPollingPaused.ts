import { useEffect, useRef, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  getAuthRecoveryEpoch,
  isAuthPollingPaused,
  subscribeAuthPollingPaused,
} from "@/lib/authPollingGate";

/** Slow recovery poll interval (ms) after recoverable 404/409/offline responses. */
export const RECOVERABLE_POLL_BACKOFF_MS = 60_000;

/** True after an authenticated request gets 401 until an authenticated identity probe succeeds. */
export function useAuthPollingPaused(): boolean {
  return useSyncExternalStore(subscribeAuthPollingPaused, isAuthPollingPaused, () => false);
}

/**
 * Subscribe to the active server's 401 polling pause and invalidate *queryKey*
 * once when an authenticated identity probe clears that pause.
 */
export function useAuthPollingRecovery(queryKey: readonly unknown[], enabled = true): boolean {
  const paused = useAuthPollingPaused();
  const recoveryEpoch = useSyncExternalStore(
    subscribeAuthPollingPaused,
    getAuthRecoveryEpoch,
    () => 0,
  );
  const queryClient = useQueryClient();
  const queryKeyRef = useRef(queryKey);
  queryKeyRef.current = queryKey;
  const seenEpochRef = useRef(recoveryEpoch);
  const wasPausedRef = useRef(paused);

  useEffect(() => {
    if (paused) {
      wasPausedRef.current = true;
      return;
    }
    if (recoveryEpoch !== seenEpochRef.current) {
      seenEpochRef.current = recoveryEpoch;
      if (wasPausedRef.current && enabled) {
        wasPausedRef.current = false;
        void queryClient.invalidateQueries({ queryKey: queryKeyRef.current });
      } else {
        wasPausedRef.current = false;
      }
    } else {
      // A server switch dropped the old pause without recovery on the same server.
      wasPausedRef.current = false;
    }
  }, [paused, recoveryEpoch, enabled, queryClient]);

  return paused;
}

/** HTTP status carried by ApiError or a status-bearing error object, or null. */
export function errorHttpStatus(error: unknown): number | null {
  if (typeof error === "object" && error !== null && "status" in error) {
    const status = (error as { status?: unknown }).status;
    if (typeof status === "number" && Number.isInteger(status)) return status;
  }
  return null;
}

/** True when a query error carries a recoverable status that should slow background polling. */
export function isPollingBackoffStatus(
  error: unknown,
  statuses: readonly number[] = [404, 409],
): boolean {
  const status = errorHttpStatus(error);
  return status !== null && statuses.includes(status);
}
