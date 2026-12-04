import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  clearClassicViewingTarget,
  formatViewingMarker,
  formatViewingTargetPath,
  lookupSentViewingSource,
  normalizeViewingTarget,
  publishActiveViewingTarget,
  publishClassicViewingTarget,
  readEffectiveViewingTarget,
  readPublishedViewingTarget,
  recordSentViewingSource,
  resetActiveViewingTargetsForTests,
  setViewingIncluded,
  setViewingSourceMode,
  usePublishedViewingTarget,
  useIsViewingIncluded,
  viewingTargetFromWorkspacePlace,
} from "./activeViewingTarget";
import { FILE_BROWSER_STORAGE_KEY, writeViewingMarkerMode } from "./fileBrowserPreferences";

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
    setViewingIncluded("conv_1", true);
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

  it("keeps an explicit session choice and honors previously submitted choices", () => {
    const fileA = { kind: "workspace", path: "src/a.ts" } as const;
    const fileB = { kind: "workspace", path: "src/b.ts" } as const;
    publishActiveViewingTarget("conv_1", fileA);
    publishActiveViewingTarget("conv_2", fileA);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();

    setViewingIncluded("conv_1", true);
    expect(readEffectiveViewingTarget("conv_1")).toEqual(fileA);
    expect(readEffectiveViewingTarget("conv_2")).toBeNull();
    publishActiveViewingTarget("conv_1", fileB);
    expect(readEffectiveViewingTarget("conv_1")).toEqual(fileB);

    setViewingIncluded("conv_1", false);
    expect(readEffectiveViewingTarget("conv_1")).toBeNull();
    expect(readEffectiveViewingTarget("conv_1", { suppressed: false })).toEqual(fileB);
    expect(readEffectiveViewingTarget("conv_1", { suppressed: true })).toBeNull();

    recordSentViewingSource("conv_1", ["stable-1", "item-1"], {
      text: "explain [Viewing: example.md]",
      generatedMarker: "[Viewing: src/a.ts]",
    });
    expect(lookupSentViewingSource("conv_1", ["item-1"])).toEqual({
      text: "explain [Viewing: example.md]",
      generatedMarker: "[Viewing: src/a.ts]",
    });
  });

  it("updates the displayed choice when the same session is toggled in another tab", () => {
    const { result } = renderHook(() => useIsViewingIncluded("conv_1"));
    expect(result.current).toBe(false);

    act(() => {
      const key = "omnigent.viewingIncluded:conv_1";
      window.localStorage.setItem(key, "true");
      window.dispatchEvent(new StorageEvent("storage", { key, storageArea: window.localStorage }));
    });
    expect(result.current).toBe(true);
  });

  it("remembers the other tab's change to an inactive session when its choice cannot be read", () => {
    const { result, rerender } = renderHook((id) => useIsViewingIncluded(id), {
      initialProps: "conv_a",
    });
    act(() => setViewingIncluded("conv_a", true));
    expect(result.current).toBe(true);
    rerender("conv_b");

    const key = "omnigent.viewingIncluded:conv_a";
    act(() => {
      localStorage.setItem(key, "false");
      window.dispatchEvent(
        new StorageEvent("storage", { key, newValue: "false", storageArea: localStorage }),
      );
    });

    const getItem = Storage.prototype.getItem;
    const storage = vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (
      this: Storage,
      name,
    ) {
      if (name === key) throw new DOMException("Temporary read failure", "SecurityError");
      return getItem.call(this, name);
    });
    try {
      rerender("conv_a");
      expect(result.current).toBe(false);
    } finally {
      storage.mockRestore();
    }
  });

  it("waits for a readable preference before saving a new session's initial choice", () => {
    writeViewingMarkerMode("checked");
    const getItem = Storage.prototype.getItem;
    const storage = vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (
      this: Storage,
      key,
    ) {
      if (key === FILE_BROWSER_STORAGE_KEY) {
        throw new DOMException("Temporary read failure", "SecurityError");
      }
      return getItem.call(this, key);
    });
    const key = "omnigent.viewingIncluded:conv_new";
    try {
      const { result } = renderHook(() => useIsViewingIncluded("conv_new"));
      expect(result.current).toBe(false);
      expect(localStorage.getItem(key)).toBeNull();
    } finally {
      storage.mockRestore();
    }

    const { result } = renderHook(() => useIsViewingIncluded("conv_new"));
    expect(result.current).toBe(true);
    expect(localStorage.getItem(key)).toBe("true");
  });
});
