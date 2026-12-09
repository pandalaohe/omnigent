// Sizing and docking rules for the file list column docked beside an open file in WorkspacePanel.

import type { PaneWidthSpec } from "@/hooks/useRememberedPaneWidth";

/** Minimum width kept for the open file viewer before the file list docks beside it. */
export const DOCKED_FILE_VIEW_MIN_WIDTH_PX = 800;

/** Default pixel width of the docked file list until the user drags its handle. */
export const DOCKED_FILE_TREE_DEFAULT_WIDTH_PX = 300;

/** Narrowest draggable width of the docked file list. */
export const DOCKED_FILE_TREE_MIN_WIDTH_PX = 220;

/** Widest draggable width of the docked file list. */
export const DOCKED_FILE_TREE_MAX_WIDTH_PX = 600;

/** Clamp a remembered (or unset) tree width to the docked file list's pixel bounds. */
export function resolveDockedFileTreeTargetWidth(rememberedWidthPx: number | null): number {
  const raw = rememberedWidthPx ?? DOCKED_FILE_TREE_DEFAULT_WIDTH_PX;
  return Math.round(
    Math.max(DOCKED_FILE_TREE_MIN_WIDTH_PX, Math.min(DOCKED_FILE_TREE_MAX_WIDTH_PX, raw)),
  );
}

/** Right-panel width required to dock the file list beside the open file view. */
export function dockedFileTreeThreshold(
  targetTreeWidthPx: number,
  fileViewMinWidthPx: number = DOCKED_FILE_VIEW_MIN_WIDTH_PX,
): number {
  return fileViewMinWidthPx + targetTreeWidthPx;
}

/** Whether a right panel of `panelWidthPx` has enough room to dock the file list. */
export function shouldDockFileTree(
  panelWidthPx: number,
  targetTreeWidthPx: number,
  fileViewMinWidthPx: number = DOCKED_FILE_VIEW_MIN_WIDTH_PX,
): boolean {
  return (
    Number.isFinite(panelWidthPx) &&
    panelWidthPx >= dockedFileTreeThreshold(targetTreeWidthPx, fileViewMinWidthPx)
  );
}

/** Fixed-pixel resize spec for the docked file list; widening the panel widens only the file view. */
export const DOCKED_FILE_TREE_WIDTH_SPEC: PaneWidthSpec = {
  preference: "dockedFileTreeWidthPx",
  defaultWidth: DOCKED_FILE_TREE_DEFAULT_WIDTH_PX,
  minWidth: DOCKED_FILE_TREE_MIN_WIDTH_PX,
  maxWidth: DOCKED_FILE_TREE_MAX_WIDTH_PX,
  roomIn: (panelWidth) => panelWidth - DOCKED_FILE_VIEW_MIN_WIDTH_PX,
  label: "Resize the docked file list",
  keyboardStep: 16,
  largeKeyboardStep: 48,
};
