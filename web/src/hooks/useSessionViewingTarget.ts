/**
 * Combines the `file_browser` viewing-marker preference, the session's active
 * Files place (tabs sidebar or classic file viewer fallback), and one-message
 * chip dismissal into the composer's live viewing target.
 */

import { useCallback, useContext, useEffect } from "react";

import {
  clearViewingTargetDismissal,
  dismissViewingTargetForMessage,
  hasPublishedViewingTarget,
  normalizeViewingTarget,
  useIsClassicViewingActive,
  useIsViewingTargetDismissed,
  usePublishedViewingTarget,
  type ViewingTarget,
} from "@/lib/activeViewingTarget";
import { useSendViewingMarker } from "@/lib/fileBrowserPreferences";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { useTabsSidebar } from "@/shell/useTabsSidebar";
import { ensureWorkspaceViewingSync } from "@/shell/workspaceTabsRouting";

export interface SessionViewingState {
  /** Active target when preference is enabled and not dismissed for this draft. */
  activeTarget: ViewingTarget | null;
  /** Dismiss the chip and marker for the current unsent draft (`✕` on chip). */
  dismissForNextMessage: () => void;
  /** Reset any remaining composer dismissal once an outgoing message is submitted. */
  consumeAfterSend: () => void;
}

/** Resolve the composer's live viewing target and one-message dismiss controls. */
export function useSessionViewingTarget(conversationId: string | undefined): SessionViewingState {
  const enabled = useSendViewingMarker();
  const tabsSidebar = useTabsSidebar();
  const fileViewer = useContext(FileViewerContext);
  const publishedTarget = usePublishedViewingTarget(conversationId);
  const isClassicActive = useIsClassicViewingActive();
  const dismissed = useIsViewingTargetDismissed(conversationId);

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

  // Prefer the tabs place when tabsSidebar is on; when classic mode is active
  // (mounted FileViewerContext or registered classic source), never fall back to
  // stale cached tabs targets. Isolated tabs-mode tests without FileViewerContext
  // read `publishedTarget`.
  const rawTarget = tabsSidebar
    ? publishedTarget
    : hasClassicContext
      ? classicTarget
      : fileViewer !== null || isClassicActive
        ? null
        : publishedTarget;

  const activeTarget = enabled && rawTarget !== null && !dismissed ? rawTarget : null;

  const dismissForNextMessage = useCallback(() => {
    if (!conversationId || !rawTarget) return;
    dismissViewingTargetForMessage(conversationId);
  }, [conversationId, rawTarget]);

  const consumeAfterSend = useCallback(() => {
    if (!conversationId) return;
    clearViewingTargetDismissal(conversationId);
  }, [conversationId]);

  return { activeTarget, dismissForNextMessage, consumeAfterSend };
}
