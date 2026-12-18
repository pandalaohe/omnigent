import { useEffect, useState } from "react";
import { fetchTestEnvironments, type TestEnvironment } from "@/lib/testEnvironmentsApi";
import { useDocumentVisible } from "@/hooks/useSystemStatus";

/** Refresh cadence while the `/system` page is visible. */
export const TEST_QUEUE_REFRESH_MS = 15_000;

export interface TestEnvironmentsState {
  environments: TestEnvironment[];
  isLoading: boolean;
  error: Error | null;
  updatedAt: number | null;
}

/**
 * Read the test environment snapshots only for the mounted `/system` page.
 *
 * One request on mount, then one every 15 s while the tab is visible and the
 * page is mounted (popup open or closed). A hidden tab makes no requests, and
 * becoming visible again fetches at once. Unmounting stops the timer and aborts
 * an in-flight read.
 */
export function useTestEnvironments(): TestEnvironmentsState {
  const visible = useDocumentVisible();
  const [environments, setEnvironments] = useState<TestEnvironment[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<Error | null>(null);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);

  useEffect(() => {
    if (!visible) return;
    let disposed = false;
    let active: AbortController | null = null;
    const load = async () => {
      active?.abort();
      const controller = new AbortController();
      active = controller;
      try {
        const next = await fetchTestEnvironments({ signal: controller.signal });
        if (disposed || controller.signal.aborted) return;
        setEnvironments(next);
        setError(null);
        setIsLoading(false);
        setUpdatedAt(Date.now());
      } catch (failure) {
        if (disposed || controller.signal.aborted) return;
        setError(
          failure instanceof Error ? failure : new Error("Test environments request failed"),
        );
        setIsLoading(false);
      }
    };
    void load();
    const timer = setInterval(() => void load(), TEST_QUEUE_REFRESH_MS);
    return () => {
      disposed = true;
      clearInterval(timer);
      active?.abort();
    };
  }, [visible]);

  return { environments, isLoading, error, updatedAt };
}
