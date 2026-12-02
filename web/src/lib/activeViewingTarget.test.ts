import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import {
  claimViewingDismissal,
  clearClassicViewingTarget,
  clearViewingTargetDismissal,
  dismissViewingTargetForMessage,
  formatViewingMarker,
  formatViewingTargetPath,
  isViewingTargetDismissed,
  lookupSentViewingSource,
  normalizeViewingTarget,
  publishActiveViewingTarget,
  publishClassicViewingTarget,
  readEffectiveViewingTarget,
  readPublishedViewingTarget,
  recordSentViewingSource,
  resetActiveViewingTargetsForTests,
  setViewingSourceMode,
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

  it("treats classic viewer null and unregistered classic state as authoritative over stale tabs state", () => {
    const source = Symbol("classic");
    publishActiveViewingTarget("conv_1", { kind: "workspace", path: "src/stale.ts" });
    publishClassicViewingTarget(source, "conv_1", null);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();

    publishClassicViewingTarget(source, "conv_1", "README.md");
    expect(readEffectiveViewingTarget("conv_1")).toEqual({ kind: "workspace", path: "README.md" });

    // Navigating away in classic mode unregisters the session target without
    // falling back to a stale cached tabs file.
    clearClassicViewingTarget(source);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();

    // Switching explicitly back to tabs mode restores tabs resolution.
    setViewingSourceMode(source, "tabs");
    expect(readEffectiveViewingTarget("conv_1")).toEqual({
      kind: "workspace",
      path: "src/stale.ts",
    });
  });

  it("reserves one-shot composer dismissal per claimed draft even across file switches", () => {
    const fileA = { kind: "workspace", path: "src/a.ts" } as const;
    const fileB = { kind: "workspace", path: "src/b.ts" } as const;
    publishActiveViewingTarget("conv_1", fileA);
    dismissViewingTargetForMessage("conv_1");
    expect(isViewingTargetDismissed("conv_1")).toBe(true);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();
    expect(readEffectiveViewingTarget("conv_1", { ignoreComposerDismissal: true })).toEqual(fileA);

    // Switching files while composing preserves the ✕ dismissal.
    publishActiveViewingTarget("conv_1", fileB);
    expect(isViewingTargetDismissed("conv_1")).toBe(true);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();

    // Submit 1 claims the dismissal cleanly; immediately re-arms for submit 2.
    expect(claimViewingDismissal("conv_1")).toBe(true);
    expect(claimViewingDismissal("conv_1")).toBe(false);
    expect(isViewingTargetDismissed("conv_1")).toBe(false);
    expect(readEffectiveViewingTarget("conv_1")).toEqual(fileB);
    expect(
      readEffectiveViewingTarget("conv_1", { suppressed: true, ignoreComposerDismissal: true }),
    ).toBeNull();

    dismissViewingTargetForMessage("conv_1");
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();
    clearViewingTargetDismissal("conv_1");
    expect(readEffectiveViewingTarget("conv_1")).toEqual(fileB);

    recordSentViewingSource("conv_1", ["stable-1", "item-1"], {
      text: "explain [Viewing: example.md]",
      generatedMarker: "[Viewing: src/a.ts]",
    });
    expect(lookupSentViewingSource("conv_1", ["item-1"])).toEqual({
      text: "explain [Viewing: example.md]",
      generatedMarker: "[Viewing: src/a.ts]",
    });
  });
});
