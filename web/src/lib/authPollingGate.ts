// Server-connection-keyed 401 polling-pause gate. Kept as a zero-import leaf
// module so tests that mock `@/lib/identity` or `@/lib/host` still see a real
// subscription store without needing extra mock exports.

let activeConnectionId: string | null = null;
let pausedConnectionId: string | null = null;
let authRecoveryEpoch = 0;
let authPauseRevision = 0;
const authPollingListeners = new Set<() => void>();
let authRecoveryHook: ((connectionId: string | null) => void) | null = null;

function notifyAuthPollingListeners(): void {
  for (const listener of authPollingListeners) listener();
}

function notifyAuthRecoveryHook(): void {
  if (!authRecoveryHook) return;
  const active =
    authPollingListeners.size > 0 &&
    pausedConnectionId !== null &&
    pausedConnectionId === activeConnectionId
      ? pausedConnectionId
      : null;
  authRecoveryHook(active);
}

/**
 * Record the currently active server connection key. When the connection
 * switches away from a paused server, the old pause is dropped immediately
 * without bumping {@link getAuthRecoveryEpoch}.
 */
export function syncAuthConnectionId(connectionId: string): void {
  if (activeConnectionId === connectionId) return;
  activeConnectionId = connectionId;
  if (pausedConnectionId !== null && pausedConnectionId !== connectionId) {
    pausedConnectionId = null;
    notifyAuthRecoveryHook();
    notifyAuthPollingListeners();
  } else {
    notifyAuthRecoveryHook();
  }
}

/**
 * Register the identity module's bounded-backoff recovery scheduler without
 * creating a circular dependency from this store into `@/lib/identity`.
 */
export function registerAuthRecoveryHook(hook: (connectionId: string | null) => void): void {
  authRecoveryHook = hook;
  notifyAuthRecoveryHook();
}

/** Monotonic counter incremented each time a 401 pause is recorded. */
export function getAuthPauseRevision(): number {
  return authPauseRevision;
}

/**
 * Pause background polling for *connectionId* after a 401.
 * Late responses for a previous server connection are ignored.
 */
export function pauseAuthPolling(connectionId: string): boolean {
  if (activeConnectionId === null) {
    activeConnectionId = connectionId;
  } else if (connectionId !== activeConnectionId) {
    return false;
  }
  authPauseRevision += 1;
  const changed = pausedConnectionId !== connectionId;
  pausedConnectionId = connectionId;
  notifyAuthRecoveryHook();
  if (changed) notifyAuthPollingListeners();
  return changed;
}

/**
 * Clear an active 401 pause for *connectionId* after an authenticated identity
 * response succeeds, bumping {@link getAuthRecoveryEpoch} so paused queries
 * invalidate once. Late completions for an earlier server or a pause recorded
 * after *observedPauseRevision* are ignored.
 */
export function clearAuthPollingOnRecovery(
  connectionId: string,
  observedPauseRevision?: number,
): boolean {
  if (activeConnectionId !== null && connectionId !== activeConnectionId) return false;
  if (pausedConnectionId !== connectionId) return false;
  if (observedPauseRevision !== undefined && authPauseRevision !== observedPauseRevision) {
    return false;
  }
  pausedConnectionId = null;
  authRecoveryEpoch += 1;
  notifyAuthRecoveryHook();
  notifyAuthPollingListeners();
  return true;
}

/** True while polling is paused for the active server connection. */
export function isAuthPollingPaused(): boolean {
  return pausedConnectionId !== null && pausedConnectionId === activeConnectionId;
}

/** True while polling is paused specifically for *connectionId* as the active server. */
export function isAuthPollingPausedFor(connectionId: string): boolean {
  return (
    pausedConnectionId !== null &&
    pausedConnectionId === connectionId &&
    connectionId === activeConnectionId
  );
}

/** Monotonic counter incremented each time an authenticated identity probe clears a pause. */
export function getAuthRecoveryEpoch(): number {
  return authRecoveryEpoch;
}

/** True when at least one subscriber is watching the 401 pause state. */
export function hasAuthPollingSubscribers(): boolean {
  return authPollingListeners.size > 0;
}

/** Subscribe to changes in {@link isAuthPollingPaused} or {@link getAuthRecoveryEpoch}. */
export function subscribeAuthPollingPaused(listener: () => void): () => void {
  authPollingListeners.add(listener);
  notifyAuthRecoveryHook();
  return () => {
    authPollingListeners.delete(listener);
    if (authPollingListeners.size === 0) notifyAuthRecoveryHook();
  };
}

/** Clear the 401 polling pause without triggering recovery invalidation (e.g. test reset). */
export function clearAuthPollingPaused(): void {
  const hadPause = pausedConnectionId !== null;
  pausedConnectionId = null;
  notifyAuthRecoveryHook();
  if (hadPause) notifyAuthPollingListeners();
}
