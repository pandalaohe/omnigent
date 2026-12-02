/**
 * Combines the `file_browser` viewing-marker preference, the session's active
 * Files place (tabs sidebar or classic file viewer fallback), and one-message
 * chip dismissal into the composer's live viewing target.
 */

import { useCallback, useContext, useEffect } from "react";

import {
  clearViewingTargetDismissal,
  dismissViewingTargetForMessage,
  formatViewingTargetPath,
  hasPublishedViewingTarget,
  normalizeViewingTarget,
  useDismissedViewingTargetKey,
  usePublishedViewingTarget,
  type ViewingTarget,
} from "@/lib/activeViewingTarget";
import { useSendViewingMarker } from "@/lib/fileBrowserPreferences";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { useTabsSidebar } from "@/shell/useTabsSidebar";
import { ensureWorkspaceViewingSync } from "@/shell/workspaceTabsRouting";

export interface SessionViewingState {
  /** Active target when preference is enabled and not dismissed for this message. */
  activeTarget: ViewingTarget | null;
  /** Dismiss the chip and marker for the next outgoing message only. */
  dismissForNextMessage: () => void;
  /** Reset any one-message dismissal once an outgoing message is submitted. */
  consumeAfterSend: () => void;
}

/** Resolve the composer's live viewing target and one-message dismiss controls. */
export function useSessionViewingTarget(conversationId: string | undefined): SessionViewingState {
  const enabled = useSendViewingMarker();
  const tabsSidebar = useTabsSidebar();
  const fileViewer = useContext(FileViewerContext);
  const publishedTarget = usePublishedViewingTarget(conversationId);
  const dismissedKey = useDismissedViewingTargetKey(conversationId);

  useEffect(() => {
    if (!enabled || !tabsSidebar || !conversationId) return;
    if (hasPublishedViewingTarget(conversationId)) return;
    void ensureWorkspaceViewingSync(conversationId);
  }, [enabled, tabsSidebar, conversationId]);

  const hasClassicContext =
    !tabsSidebar &&
    fileViewer?.conversationId === conversationId &&
    fileViewer?.viewingFilePath !== undefined;
  const classicTarget = hasClassicContext
    ? normalizeViewingTarget(fileViewer.viewingFilePath)
    : null;

  // Prefer the tabs place when tabsSidebar is on; when the classic viewer is
  // mounted for this session its state (even `null`) is authoritative, while
  // isolated component tests without FileViewerContext fall back to tabs.
  const rawTarget = tabsSidebar
    ? publishedTarget
    : hasClassicContext
      ? classicTarget
      : publishedTarget;
  const rawKey = rawTarget ? formatViewingTargetPath(rawTarget) : null;

  // Clear one-shot dismissal if the file closed or switched to another file.
  useEffect(() => {
    if (!conversationId || dismissedKey === null) return;
    if (dismissedKey !== rawKey) clearViewingTargetDismissal(conversationId);
  }, [conversationId, dismissedKey, rawKey]);

  const activeTarget = enabled && rawTarget !== null && dismissedKey !== rawKey ? rawTarget : null;

  const dismissForNextMessage = useCallback(() => {
    if (!conversationId || !rawTarget) return;
    dismissViewingTargetForMessage(conversationId, rawTarget);
  }, [conversationId, rawTarget]);

  const consumeAfterSend = useCallback(() => {
    if (!conversationId) return;
    clearViewingTargetDismissal(conversationId);
  }, [conversationId]);

  return { activeTarget, dismissForNextMessage, consumeAfterSend };
}
