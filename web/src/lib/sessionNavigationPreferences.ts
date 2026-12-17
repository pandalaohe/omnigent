import { queueUserPreferencePatch } from "./userPreferencesSync";

export const SESSION_NAVIGATION_STORAGE_KEY = "omnigent:session-navigation";
export const SESSION_NAVIGATION_CHANGED_EVENT = "omnigent:session-navigation-changed";

export const MAX_SESSION_POLLING_WINDOW_HOURS = 24 * 365;

export type NativeMobileHeaderMode = "server" | "conversation-title";
export type AdvanceAfterSendMode = "off" | "phone" | "everywhere";

export interface SessionNavigationPreferences {
  showTaskBoard?: boolean;
  /** Null keeps the official behavior: every non-archived session participates. */
  pollingActiveWindowHours: number | null;
  /** On (the default): unread B/G sessions do not jump the poll's unread queue. */
  deprioritizeBackgroundSessions: boolean;
  /** Show the unofficial current-session Goal frame and sidebar G markers. */
  showGoalSessionMarkers: boolean;
  /** Open a selected session at its newest transcript content. */
  scrollToBottomOnSessionOpen: boolean;
  /** Native iOS defaults to its official top-of-screen Server switcher. */
  nativeMobileHeaderMode: NativeMobileHeaderMode;
  /** Optional triage jump after sending in an existing chat: off | phone | everywhere. */
  advanceAfterSend?: AdvanceAfterSendMode;
}

const DEFAULT_PREFERENCES: SessionNavigationPreferences = {
  showTaskBoard: true,
  pollingActiveWindowHours: null,
  deprioritizeBackgroundSessions: true,
  showGoalSessionMarkers: true,
  scrollToBottomOnSessionOpen: true,
  nativeMobileHeaderMode: "server",
  advanceAfterSend: "off",
};

function normalizePollingWindow(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  const hours = Math.round(value);
  if (hours < 1) return null;
  return Math.min(hours, MAX_SESSION_POLLING_WINDOW_HOURS);
}

function normalizeAdvanceAfterSend(value: unknown): AdvanceAfterSendMode {
  if (value === "phone" || value === "everywhere") return value;
  return "off";
}

function normalizePreferences(value: unknown): SessionNavigationPreferences {
  if (!value || typeof value !== "object") return { ...DEFAULT_PREFERENCES };
  const candidate = value as Partial<SessionNavigationPreferences>;
  return {
    showTaskBoard: candidate.showTaskBoard !== false,
    pollingActiveWindowHours: normalizePollingWindow(candidate.pollingActiveWindowHours),
    deprioritizeBackgroundSessions: candidate.deprioritizeBackgroundSessions !== false,
    showGoalSessionMarkers: candidate.showGoalSessionMarkers !== false,
    scrollToBottomOnSessionOpen: candidate.scrollToBottomOnSessionOpen !== false,
    nativeMobileHeaderMode:
      candidate.nativeMobileHeaderMode === "conversation-title" ? "conversation-title" : "server",
    advanceAfterSend: normalizeAdvanceAfterSend(candidate.advanceAfterSend),
  };
}

function isDefaultPreferences(normalized: SessionNavigationPreferences): boolean {
  return (
    normalized.pollingActiveWindowHours === DEFAULT_PREFERENCES.pollingActiveWindowHours &&
    normalized.showTaskBoard === DEFAULT_PREFERENCES.showTaskBoard &&
    normalized.deprioritizeBackgroundSessions ===
      DEFAULT_PREFERENCES.deprioritizeBackgroundSessions &&
    normalized.showGoalSessionMarkers === DEFAULT_PREFERENCES.showGoalSessionMarkers &&
    normalized.scrollToBottomOnSessionOpen === DEFAULT_PREFERENCES.scrollToBottomOnSessionOpen &&
    normalized.nativeMobileHeaderMode === DEFAULT_PREFERENCES.nativeMobileHeaderMode &&
    normalized.advanceAfterSend === DEFAULT_PREFERENCES.advanceAfterSend
  );
}

export function readSessionNavigationPreferences(): SessionNavigationPreferences {
  if (typeof window === "undefined") return { ...DEFAULT_PREFERENCES };
  try {
    const raw = window.localStorage.getItem(SESSION_NAVIGATION_STORAGE_KEY);
    return raw ? normalizePreferences(JSON.parse(raw)) : { ...DEFAULT_PREFERENCES };
  } catch {
    return { ...DEFAULT_PREFERENCES };
  }
}

export function writeSessionNavigationPreferences(preferences: SessionNavigationPreferences): void {
  if (typeof window === "undefined") return;
  const normalized = normalizePreferences(preferences);
  const isDefault = isDefaultPreferences(normalized);
  try {
    if (isDefault) {
      window.localStorage.removeItem(SESSION_NAVIGATION_STORAGE_KEY);
    } else {
      window.localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify(normalized));
    }
  } catch {
    // Storage denial or quota exhaustion must not break navigation.
  }
  window.dispatchEvent(new Event(SESSION_NAVIGATION_CHANGED_EVENT));
  queueUserPreferencePatch("session_navigation", isDefault ? null : normalized);
}

/** Whether sending a message should auto-advance on the current device. */
export function shouldAdvanceAfterSend(
  mode: AdvanceAfterSendMode | undefined,
  isPhone: boolean,
): boolean {
  if (mode === "everywhere") return true;
  if (mode === "phone") return isPhone;
  return false;
}

/**
 * Whether a session belongs to the optional active polling window.
 * `updated_at` is the list endpoint's Unix-seconds activity/sort timestamp.
 */
export function isSessionInsidePollingWindow(
  updatedAtSeconds: number,
  activeWindowHours: number | null,
  nowMs = Date.now(),
): boolean {
  if (activeWindowHours === null) return true;
  if (!Number.isFinite(updatedAtSeconds)) return false;
  return updatedAtSeconds >= Math.floor(nowMs / 1000) - activeWindowHours * 60 * 60;
}

/** Whether the fork's optional header mode hides the floating native server pill. */
export function shouldHideNativeServerSwitcher({
  sidebarOpen,
  headerMode,
  serverSwitcherHidden,
}: {
  frontmost: boolean;
  sidebarOpen: boolean;
  headerMode: NativeMobileHeaderMode;
  serverSwitcherHidden: boolean;
}): boolean {
  if (headerMode === "server") return serverSwitcherHidden;
  return !sidebarOpen;
}
