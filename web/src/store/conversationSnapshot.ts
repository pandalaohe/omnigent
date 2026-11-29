/**
 * The snapshot a conversation paints from when it binds: the session metadata
 * plus the newest page of items.
 */
import type { QueryClient } from "@tanstack/react-query";
import { inspectSessionQuery, trackRefreshedSessionRead } from "@/hooks/useSession";
import {
  fetchSessionItemsPage,
  getSessionSlim,
  INITIAL_WINDOW_ITEMS,
  type SessionItemsPage,
} from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";

/** Session metadata and the newest page of items: everything a bind paints from. */
export interface ConversationSnapshot {
  session: Session;
  page: SessionItemsPage;
}

/** How a snapshot's reads repeat and how long one attempt may take. */
export interface SnapshotReadPolicy {
  /** Repeats a read whose failure a retry can fix; `attempt` counts from 0. */
  withRetries: <T>(read: (attempt: number) => Promise<T>) => Promise<T>;
  /** Bounds one attempt, aborting its signal and rejecting with a `TimeoutError`. */
  withDeadline: <T>(read: (signal: AbortSignal) => Promise<T>, attempt: number) => Promise<T>;
}

function isTimeoutError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "TimeoutError";
}

/**
 * Fetch the snapshot a cold bind paints from. Always refetches the session
 * (`staleTime: 0`): a cached one can predate items committed while the user was
 * elsewhere. `retry: false` because the policy owns retries.
 */
export async function fetchConversationSnapshot(
  client: QueryClient,
  id: string,
  { withRetries, withDeadline }: SnapshotReadPolicy,
): Promise<ConversationSnapshot> {
  const queryKey = ["session", id];
  // Set once a session read times out, and kept set through later failures: the shared
  // read it may have joined is still the one that never answers.
  let sessionReadTimedOut = false;
  const readSession = (attempt: number): Promise<Session> =>
    withDeadline((signal) => {
      const {
        active: hasExistingRead,
        refreshed: joinsRefreshedRead,
        promise: existingPromise,
      } = inspectSessionQuery(client, id);
      // Only join an in-flight ["session", id] read that carries equivalent
      // refreshState=true freshness and has not timed out; metadata-only, paused,
      // or untracked reads are bypassed directly without cancelling their caller.
      if (hasExistingRead && (!joinsRefreshedRead || sessionReadTimedOut)) {
        return getSessionSlim(id, { refreshState: true, signal }).then((fresh) => {
          const existingQuery = client.getQueryCache().find({ queryKey, exact: true });
          client.setQueryData(queryKey, fresh);
          // Keep a late-settling metadata-only fetch from overwriting this newer refreshed snapshot.
          if (
            !joinsRefreshedRead &&
            existingPromise &&
            existingQuery &&
            existingQuery.promise === existingPromise
          ) {
            const unsubscribe = client.getQueryCache().subscribe((event) => {
              if (event.query !== existingQuery) return;
              if (event.type === "removed") {
                unsubscribe();
                return;
              }
              if (event.type !== "updated") return;
              if (event.action.type === "success" && event.action.manual !== true) {
                unsubscribe();
                client.setQueryData(queryKey, fresh);
              } else if (
                event.action.type === "success" ||
                event.action.type === "fetch" ||
                event.action.type === "error" ||
                event.action.type === "setState"
              ) {
                unsubscribe();
              }
            });
          }
          return fresh;
        });
      }
      const fetchPromise = client.fetchQuery({
        queryKey,
        queryFn: ({ signal: querySignal }) =>
          trackRefreshedSessionRead(
            client,
            id,
            () => getSessionSlim(id, { refreshState: true, signal: querySignal }),
            querySignal,
          ),
        staleTime: 0,
        retry: false,
      });
      // An attempt that starts the request drops only that fetch on timeout, so the
      // retry reads afresh. One that joins another caller's read leaves it alone.
      if (!hasExistingRead) {
        const ownQueryPromise = client.getQueryCache().find({ queryKey, exact: true })?.promise;
        signal.addEventListener(
          "abort",
          () => {
            const currentPromise = client.getQueryCache().find({ queryKey, exact: true })?.promise;
            if (ownQueryPromise && currentPromise === ownQueryPromise) {
              void client.cancelQueries({ queryKey, exact: true });
            }
          },
          { once: true },
        );
      }
      return fetchPromise;
    }, attempt).catch((error: unknown) => {
      if (isTimeoutError(error)) sessionReadTimedOut = true;
      throw error;
    });
  // Each read retries on its own, so a failed one doesn't repeat the other.
  const [session, page] = await Promise.all([
    withRetries(readSession),
    withRetries((attempt) =>
      withDeadline(
        (signal) => fetchSessionItemsPage(id, { limit: INITIAL_WINDOW_ITEMS, signal }),
        attempt,
      ),
    ),
  ]);
  return { session, page };
}
