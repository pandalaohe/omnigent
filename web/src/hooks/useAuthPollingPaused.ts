import { useSyncExternalStore } from "react";
import { isAuthPollingPaused, subscribeAuthPollingPaused } from "@/lib/authPollingGate";

/** True after an authenticated request gets 401 until re-authentication succeeds. */
export function useAuthPollingPaused(): boolean {
  return useSyncExternalStore(subscribeAuthPollingPaused, isAuthPollingPaused, () => false);
}

/** HTTP status carried by ApiError or a status-bearing error object, or null. */
export function errorHttpStatus(error: unknown): number | null {
  if (typeof error === "object" && error !== null && "status" in error) {
    const status = (error as { status?: unknown }).status;
    if (typeof status === "number" && Number.isInteger(status)) return status;
  }
  return null;
}

/** True when a query error carries a status that should stop background polling. */
export function isPollingTerminalStatus(
  error: unknown,
  statuses: readonly number[] = [401, 404, 409],
): boolean {
  const status = errorHttpStatus(error);
  return status !== null && statuses.includes(status);
}
