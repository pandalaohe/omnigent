import { describe, expect, it } from "vitest";

import { clampPaneWidth } from "@/hooks/useRememberedPaneWidth";
import {
  DOCKED_FILE_TREE_DEFAULT_WIDTH_PX,
  DOCKED_FILE_TREE_MAX_WIDTH_PX,
  DOCKED_FILE_TREE_MIN_WIDTH_PX,
  DOCKED_FILE_TREE_WIDTH_SPEC,
  DOCKED_FILE_VIEW_MIN_WIDTH_PX,
  dockedFileTreeThreshold,
  shouldDockFileTree,
} from "./workspaceDockedFileTree";

describe("workspaceDockedFileTree", () => {
  it("clamps remembered widths through the pane width spec and floors fractional room", () => {
    expect(clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 450, null)).toBe(450);
    expect(clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 100, null)).toBe(
      DOCKED_FILE_TREE_MIN_WIDTH_PX,
    );
    expect(clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 1200, null)).toBe(
      DOCKED_FILE_TREE_MAX_WIDTH_PX,
    );
    expect(clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 360.6, null)).toBe(361);
    // Fractional panel width must floor available room so dragging cannot round above threshold.
    const fractionalPanel = DOCKED_FILE_VIEW_MIN_WIDTH_PX + 300.625;
    expect(clampPaneWidth(DOCKED_FILE_TREE_WIDTH_SPEC, 400, fractionalPanel)).toBe(300);
    expect(shouldDockFileTree(fractionalPanel, 300)).toBe(true);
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
