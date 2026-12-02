// Shared 401 polling-pause gate. Kept in its own module so tests that mock
// `@/lib/identity` still see a real subscription store.

let authPollingPaused = false;
const authPollingListeners = new Set<() => void>();

/** Set or clear the 401 polling pause and notify active subscribers. */
export function setAuthPollingPaused(paused: boolean): void {
  if (authPollingPaused === paused) return;
  authPollingPaused = paused;
  for (const listener of authPollingListeners) listener();
}

/** True after an authenticated request gets 401 until re-authentication succeeds. */
export function isAuthPollingPaused(): boolean {
  return authPollingPaused;
}

/** Subscribe to changes in {@link isAuthPollingPaused}. */
export function subscribeAuthPollingPaused(listener: () => void): () => void {
  authPollingListeners.add(listener);
  return () => {
    authPollingListeners.delete(listener);
  };
}

/** Clear the 401 polling pause (e.g. after re-authentication or in tests). */
export function clearAuthPollingPaused(): void {
  setAuthPollingPaused(false);
}
