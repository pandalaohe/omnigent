import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import {
  clearClassicViewingTarget,
  clearViewingTargetDismissalIfMatching,
  dismissViewingTargetForMessage,
  dismissViewingTargetKeyIfCurrent,
  formatViewingMarker,
  formatViewingTargetPath,
  lookupSentViewingSource,
  normalizeViewingTarget,
  publishActiveViewingTarget,
  publishClassicViewingTarget,
  readEffectiveViewingTarget,
  readPublishedViewingTarget,
  readViewingDismissalRecord,
  recordSentViewingSource,
  resetActiveViewingTargetsForTests,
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

  it("treats classic viewer null as authoritative over stale tabs state", () => {
    const source = Symbol("classic");
    publishActiveViewingTarget("conv_1", { kind: "workspace", path: "src/stale.ts" });
    publishClassicViewingTarget(source, "conv_1", null);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();

    publishClassicViewingTarget(source, "conv_1", "README.md");
    expect(readEffectiveViewingTarget("conv_1")).toEqual({ kind: "workspace", path: "README.md" });

    clearClassicViewingTarget(source);
    expect(readEffectiveViewingTarget("conv_1")).toEqual({
      kind: "workspace",
      path: "src/stale.ts",
    });
  });

  it("scopes dismissal by session+file+nonce and stores sent viewing sources by alias ids", () => {
    const target = { kind: "workspace", path: "src/a.ts" } as const;
    publishActiveViewingTarget("conv_1", target);
    const dismissal = dismissViewingTargetForMessage("conv_1", target);
    expect(readViewingDismissalRecord("conv_1")).toEqual(dismissal);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();
    expect(readEffectiveViewingTarget("conv_1", { ignoreComposerDismissal: true })).toEqual(target);
    expect(
      readEffectiveViewingTarget("conv_1", {
        ignoreComposerDismissal: true,
        suppressedKey: "src/a.ts",
      }),
    ).toBeNull();

    clearViewingTargetDismissalIfMatching("conv_1", "src/a.ts", dismissal.nonce + 99);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();

    clearViewingTargetDismissalIfMatching("conv_1", "src/a.ts", dismissal.nonce);
    expect(readEffectiveViewingTarget("conv_1")).toEqual(target);

    dismissViewingTargetKeyIfCurrent("conv_1", "src/a.ts");
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();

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
