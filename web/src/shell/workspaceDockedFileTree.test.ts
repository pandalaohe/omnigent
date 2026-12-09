import { describe, expect, it } from "vitest";

import { clampPaneWidth } from "@/hooks/useRememberedPaneWidth";
import {
  DOCKED_FILE_TREE_DEFAULT_WIDTH_PX,
  DOCKED_FILE_TREE_MAX_WIDTH_PX,
  DOCKED_FILE_TREE_MIN_WIDTH_PX,
  DOCKED_FILE_TREE_WIDTH_SPEC,
  DOCKED_FILE_VIEW_MIN_WIDTH_PX,
  dockedFileTreeThreshold,
  resolveDockedFileTreeTargetWidth,
  shouldDockFileTree,
} from "./workspaceDockedFileTree";

describe("workspaceDockedFileTree", () => {
  it("resolves the default and clamps remembered widths within bounds", () => {
    expect(resolveDockedFileTreeTargetWidth(null)).toBe(DOCKED_FILE_TREE_DEFAULT_WIDTH_PX);
    expect(resolveDockedFileTreeTargetWidth(450)).toBe(450);
    expect(resolveDockedFileTreeTargetWidth(100)).toBe(DOCKED_FILE_TREE_MIN_WIDTH_PX);
    expect(resolveDockedFileTreeTargetWidth(1200)).toBe(DOCKED_FILE_TREE_MAX_WIDTH_PX);
    expect(resolveDockedFileTreeTargetWidth(360.6)).toBe(361);
  });

  it("computes the docking threshold from file-view minimum plus target tree width", () => {
    const defaultThreshold = DOCKED_FILE_VIEW_MIN_WIDTH_PX + DOCKED_FILE_TREE_DEFAULT_WIDTH_PX;
    expect(dockedFileTreeThreshold(DOCKED_FILE_TREE_DEFAULT_WIDTH_PX)).toBe(defaultThreshold);
    expect(shouldDockFileTree(defaultThreshold - 1, DOCKED_FILE_TREE_DEFAULT_WIDTH_PX)).toBe(false);
    expect(shouldDockFileTree(defaultThreshold, DOCKED_FILE_TREE_DEFAULT_WIDTH_PX)).toBe(true);
    expect(shouldDockFileTree(defaultThreshold + 400, DOCKED_FILE_TREE_DEFAULT_WIDTH_PX)).toBe(
      true,
    );
    expect(shouldDockFileTree(0, DOCKED_FILE_TREE_DEFAULT_WIDTH_PX)).toBe(false);
    expect(shouldDockFileTree(Number.NaN, DOCKED_FILE_TREE_DEFAULT_WIDTH_PX)).toBe(false);
  });

  it("tracks a remembered tree width in the docking threshold", () => {
    const remembered = 450;
    const threshold = DOCKED_FILE_VIEW_MIN_WIDTH_PX + remembered;
    expect(dockedFileTreeThreshold(remembered)).toBe(threshold);
    expect(shouldDockFileTree(threshold - 1, remembered)).toBe(false);
    expect(shouldDockFileTree(threshold, remembered)).toBe(true);
  });

  it("keeps tree width fixed as the panel widens while reserving file-view room", () => {
    expect(DOCKED_FILE_TREE_WIDTH_SPEC.preference).toBe("dockedFileTreeWidthPx");
    expect(DOCKED_FILE_TREE_WIDTH_SPEC.growsWithRoom).toBeFalsy();
    // Widening the panel does not widen the tree beyond the user's chosen width.
    expect(clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 300, 1200)).toBe(300);
    expect(clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 300, 1800)).toBe(300);
    // Dragging the tree wider cannot squeeze the file view below its minimum width.
    expect(
      clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 550, DOCKED_FILE_VIEW_MIN_WIDTH_PX + 400),
    ).toBe(400);
    // Even in an ultra-wide panel, the tree respects its maximum width cap.
    expect(clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 900, 2400)).toBe(
      DOCKED_FILE_TREE_MAX_WIDTH_PX,
    );
  });
});
