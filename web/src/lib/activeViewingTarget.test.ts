import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import {
  formatViewingMarker,
  formatViewingTargetPath,
  normalizeViewingTarget,
  publishActiveViewingTarget,
  readPublishedViewingTarget,
  resetActiveViewingTargetsForTests,
  stripTrailingViewingMarker,
  stripTrailingViewingMarkerFromDraft,
  usePublishedViewingTarget,
  viewingTargetFromWorkspacePlace,
} from "./activeViewingTarget";

describe("activeViewingTarget", () => {
  beforeEach(() => {
    resetActiveViewingTargetsForTests();
  });

  it("formats workspace and shared-folder viewing markers cleanly", () => {
    expect(formatViewingMarker("src/app.ts")).toBe("[Viewing: src/app.ts]");
    expect(formatViewingMarker({ kind: "workspace", path: "docs/guide.md" })).toBe(
      "[Viewing: docs/guide.md]",
    );
    expect(
      formatViewingMarker({ kind: "shared", folderId: "sharebox", path: "outbox/report.md" }),
    ).toBe("[Viewing: shared:sharebox/outbox/report.md]");
    expect(
      formatViewingTargetPath({ kind: "shared", folderId: "sharebox", path: "/nested/file.txt" }),
    ).toBe("shared:sharebox/nested/file.txt");
    expect(formatViewingMarker(null)).toBeNull();
    expect(formatViewingMarker("")).toBeNull();
    expect(normalizeViewingTarget("   ")).toBeNull();
  });

  it("derives targets only from active Files places with a path", () => {
    expect(viewingTargetFromWorkspacePlace({ kind: "files", path: "src/index.ts" })).toEqual({
      kind: "workspace",
      path: "src/index.ts",
    });
    expect(viewingTargetFromWorkspacePlace({ kind: "files" })).toBeNull();
    expect(viewingTargetFromWorkspacePlace({ kind: "changes", path: "src/index.ts" })).toBeNull();
    expect(viewingTargetFromWorkspacePlace({ kind: "terminal" })).toBeNull();
    expect(viewingTargetFromWorkspacePlace(undefined)).toBeNull();
  });

  it("publishes and subscribes per conversation without leaking across sessions", () => {
    const { result, rerender } = renderHook(
      ({ sessionId }: { sessionId: string }) => usePublishedViewingTarget(sessionId),
      { initialProps: { sessionId: "conv_1" } },
    );
    expect(result.current).toBeNull();

    act(() => {
      publishActiveViewingTarget("conv_1", { kind: "workspace", path: "src/a.ts" });
      publishActiveViewingTarget("conv_2", { kind: "workspace", path: "src/b.ts" });
    });
    expect(result.current).toEqual({ kind: "workspace", path: "src/a.ts" });
    expect(readPublishedViewingTarget("conv_2")).toEqual({ kind: "workspace", path: "src/b.ts" });

    rerender({ sessionId: "conv_2" });
    expect(result.current).toEqual({ kind: "workspace", path: "src/b.ts" });

    act(() => {
      publishActiveViewingTarget("conv_2", null);
    });
    expect(result.current).toBeNull();
  });

  it("strips only trailing Viewing markers when recalling messages", () => {
    expect(stripTrailingViewingMarker("explain this\n\n[Viewing: src/a.ts]")).toBe("explain this");
    expect(stripTrailingViewingMarker("[Viewing: src/a.ts]")).toBe("");
    expect(stripTrailingViewingMarker("note [Viewing: src/a.ts] mid sentence")).toBe(
      "note [Viewing: src/a.ts] mid sentence",
    );
    expect(
      stripTrailingViewingMarkerFromDraft("> quote\n\ncheck this\n\n[Viewing: src/a.ts]", {
        version: 1,
        quotes: [{ before: "", text: "quote" }],
        text: "check this\n\n[Viewing: src/a.ts]",
      }),
    ).toEqual({
      text: "> quote\n\ncheck this",
      replyDraft: {
        version: 1,
        quotes: [{ before: "", text: "quote" }],
        text: "check this",
      },
    });
  });
});
