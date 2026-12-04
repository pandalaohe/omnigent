// Each open browser tab's last page, kept in the per-session workspace store.
// The shell destroys its native views on sign-out, a session-expiry reconnect
// and quit; a tab that outlives its view retains the address for manual navigation.

import { mainBrowserTabs } from "@/components/BrowserPane/agentTools/tabStore";
import { parseBrowserViewId } from "./browserTabs";
import { getCurrentUserId, resolveIdentity, subscribeIdentity } from "./identity";
import {
  isPersistableBrowserUrl,
  readSessionWorkspaceState,
  sanitizeSavedBrowserPage,
  writeSessionWorkspaceState,
} from "./sessionWorkspaceState";

interface BrowserUrlChange {
  conversationId: string;
  url: string;
  title?: string;
  faviconUrl?: string | null;
}

interface BrowserPagesBridge {
  onBrowserUrlChanged?: (callback: (change: BrowserUrlChange) => void) => () => void;
  onBrowserViewClosed?: (callback: (view: { conversationId: string }) => void) => () => void;
}

/** A tab's page as shown to the user who visited it. */
export interface BrowserTabPage {
  url: string;
  title?: string;
  faviconUrl?: string;
}

/** A view's saved page for `userId` (default: the signed-in user), or null if another account visited it. */
export function readSavedBrowserPage(
  viewId: string,
  userId: string | null = getCurrentUserId(),
): BrowserTabPage | null {
  if (!userId) return null;
  const { conversationId, tabId } = parseBrowserViewId(viewId);
  const saved = readSessionWorkspaceState(conversationId).browserPages?.[tabId];
  if (saved?.owner !== userId) return null;
  return {
    url: saved.url,
    ...(saved.title !== undefined ? { title: saved.title } : {}),
    ...(saved.faviconUrl !== undefined ? { faviconUrl: saved.faviconUrl } : {}),
  };
}

/**
 * Save a view's page for the signed-in user while its tab is open; other pages are ignored.
 * `faviconUrl === undefined` preserves an existing icon for the same URL (compatible with older
 * shells), while `faviconUrl === null` clears it explicitly.
 */
export function saveBrowserPage(
  viewId: string,
  url: string | undefined,
  title?: string,
  faviconUrl?: string | null,
): void {
  const owner = getCurrentUserId();
  if (!owner) return;
  const { conversationId, tabId } = parseBrowserViewId(viewId);
  const state = readSessionWorkspaceState(conversationId);
  const openTabs = mainBrowserTabs(conversationId)?.tabs ?? state.openBrowsers ?? [];
  if (!openTabs.includes(tabId)) return;
  const saved = state.browserPages?.[tabId];
  // An in-page navigation or omitted field keeps what this URL already learned; null clears it.
  const sameUrl = saved?.owner === owner && saved.url === url;
  const knownTitle = sameUrl ? saved.title : undefined;
  const knownFavicon = sameUrl ? saved.faviconUrl : undefined;
  const nextFavicon =
    faviconUrl === null ? undefined : faviconUrl !== undefined ? faviconUrl : knownFavicon;
  const page = sanitizeSavedBrowserPage({
    url,
    title: title || knownTitle,
    faviconUrl: nextFavicon,
    owner,
  });
  if (!page) return;
  if (
    saved?.owner === owner &&
    saved.url === page.url &&
    saved.title === page.title &&
    saved.faviconUrl === page.faviconUrl
  ) {
    return;
  }
  writeSessionWorkspaceState(conversationId, {
    browserPages: { ...state.browserPages, [tabId]: page },
  });
}

/** Save every view's navigations, background tabs and agent navigations included; returns the unsubscribe. */
export function startSavingBrowserPages(): () => void {
  if (typeof window === "undefined") return () => {};
  const bridge = (window as unknown as { omnigentDesktop?: BrowserPagesBridge }).omnigentDesktop;
  if (!bridge?.onBrowserUrlChanged) return () => {};
  let active = true;
  // Keep unowned events in memory only, until this app's identity resolves.
  const pending = new Map<string, BrowserUrlChange>();
  const savePending = () => {
    if (!active || !getCurrentUserId()) return;
    for (const change of pending.values()) {
      saveBrowserPage(change.conversationId, change.url, change.title, change.faviconUrl);
    }
    pending.clear();
  };
  const unsubscribeIdentity = subscribeIdentity(savePending);
  void resolveIdentity()
    .then(savePending)
    .catch(() => {});
  const unsubscribe = bridge.onBrowserUrlChanged((change) => {
    if (!active || !isPersistableBrowserUrl(change.url)) return;
    if (!getCurrentUserId()) {
      const previous = pending.get(change.conversationId);
      const sameUrl = previous?.url === change.url;
      pending.set(change.conversationId, {
        ...change,
        title: change.title || (sameUrl ? previous.title : undefined),
        faviconUrl:
          change.faviconUrl !== undefined
            ? change.faviconUrl
            : sameUrl
              ? previous.faviconUrl
              : undefined,
      });
      return;
    }
    pending.delete(change.conversationId);
    saveBrowserPage(change.conversationId, change.url, change.title, change.faviconUrl);
  });
  const unsubscribeClosed = bridge.onBrowserViewClosed?.(({ conversationId }) => {
    pending.delete(conversationId);
  });
  return () => {
    active = false;
    pending.clear();
    unsubscribeIdentity();
    unsubscribe();
    unsubscribeClosed?.();
  };
}
