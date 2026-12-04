/**
 * Combines the `file_browser` viewing-marker preference, the session's active
 * Files place (tabs sidebar or classic file viewer fallback), and the session's
 * inclusion choice into the composer's live viewing state.
 */

import { useCallback, useContext, useEffect } from "react";

import {
  hasPublishedViewingTarget,
  normalizeViewingTarget,
  useIsClassicViewingActive,
  setViewingIncluded,
  useIsViewingIncluded,
  usePublishedViewingTarget,
  type ViewingTarget,
} from "@/lib/activeViewingTarget";
import { useAvailableViewingMarkerMode } from "@/lib/fileBrowserPreferences";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { useTabsSidebar } from "@/shell/useTabsSidebar";
import { ensureWorkspaceViewingSync } from "@/shell/workspaceTabsRouting";

export interface SessionViewingState {
  target: ViewingTarget | null;
  included: boolean;
  toggleIncluded: () => void;
}

export function useSessionViewingTarget(conversationId: string | undefined): SessionViewingState {
  const mode = useAvailableViewingMarkerMode();
  const enabled = mode !== null && mode !== "hidden";
  const tabsSidebar = useTabsSidebar();
  const fileViewer = useContext(FileViewerContext);
  const publishedTarget = usePublishedViewingTarget(conversationId);
  const isClassicActive = useIsClassicViewingActive();
  const included = useIsViewingIncluded(conversationId);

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

  const toggleIncluded = useCallback(() => {
    if (conversationId) setViewingIncluded(conversationId, !included);
  }, [conversationId, included]);

  return { target: enabled ? rawTarget : null, included, toggleIncluded };
}
