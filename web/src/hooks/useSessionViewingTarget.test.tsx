import { act, renderHook } from "@testing-library/react";
import { type ReactNode, useMemo } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  publishActiveViewingTarget,
  readEffectiveViewingTarget,
  resetActiveViewingTargetsForTests,
} from "@/lib/activeViewingTarget";
import { FILE_BROWSER_STORAGE_KEY, writeViewingMarkerMode } from "@/lib/fileBrowserPreferences";
import { applyViewingMarkerToOutgoing } from "@/lib/outgoingComposerMessage";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FileViewerContext } from "@/shell/FileViewerContext";
import {
  resetWorkspaceTabsSessionsForTests,
  workspaceTabsSession,
} from "@/shell/workspaceTabs/workspaceTabsSessions";
import { useSessionViewingTarget } from "./useSessionViewingTarget";

function wrapWithTabs(serverInfo = FALLBACK_SERVER_INFO, viewingFilePath?: string | null) {
  return function Wrapper({ children }: { children: ReactNode }) {
    const viewerContext = useMemo(
      () => ({
        openFile: () => {},
        openGithubTab: () => {},
        isChangedPath: () => false,
        conversationId: "conv_1",
        workspaceRoot: "/opt/work/omnigent",
        workspaceHome: "/opt/work",
        viewingFilePath,
      }),
      [],
    );
    return (
      <CapabilitiesProvider info={serverInfo}>
        <FileViewerContext.Provider value={viewerContext}>{children}</FileViewerContext.Provider>
      </CapabilitiesProvider>
    );
  };
}

describe("useSessionViewingTarget", () => {
  beforeEach(() => {
    localStorage.clear();
    resetWorkspaceTabsSessionsForTests();
    resetActiveViewingTargetsForTests();
  });

  afterEach(() => {
    localStorage.clear();
    resetWorkspaceTabsSessionsForTests();
    resetActiveViewingTargetsForTests();
  });

  it("tracks active Files place switches, closing, session inclusion, and the hidden setting", async () => {
    const info = {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, workspace_sidebar_v2: true },
    };
    const { store } = workspaceTabsSession("conv_1");

    const { result } = renderHook(() => useSessionViewingTarget("conv_1"), {
      wrapper: wrapWithTabs(info),
    });
    expect(result.current.target).toBeNull();

    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/first.ts" } }, { opener: "user" });
    });
    expect(result.current.target).toEqual({ kind: "workspace", path: "src/first.ts" });

    expect(result.current.included).toBe(false);
    act(() => result.current.toggleIncluded());
    expect(result.current.included).toBe(true);
    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/second.ts" } }, { opener: "user" });
    });
    expect(result.current.target).toEqual({ kind: "workspace", path: "src/second.ts" });
    expect(result.current.included).toBe(true);

    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    expect(result.current.target).toBeNull();

    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/second.ts" } }, { opener: "user" });
    });
    expect(result.current.target).toEqual({ kind: "workspace", path: "src/second.ts" });

    const selectedId = store.selectedTabId()!;
    await act(async () => {
      await store.navigate(selectedId, { kind: "files" }, { replace: true });
    });
    expect(result.current.target).toBeNull();

    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/third.ts" } }, { opener: "user" });
    });
    expect(result.current.target).toEqual({ kind: "workspace", path: "src/third.ts" });
    act(() => {
      writeViewingMarkerMode("hidden");
    });
    expect(result.current.target).toBeNull();
    act(() => {
      writeViewingMarkerMode("unchecked");
    });
    expect(result.current.included).toBe(true);

    const { result: another, rerender } = renderHook(({ id }) => useSessionViewingTarget(id), {
      initialProps: { id: "conv_2" },
      wrapper: wrapWithTabs(info),
    });
    expect(another.current.included).toBe(false);
    act(() => {
      writeViewingMarkerMode("checked");
    });
    expect(another.current.included).toBe(false);
    rerender({ id: "conv_3" });
    expect(another.current.included).toBe(true);
  });

  it("supports classic file viewer path when tabs sidebar is disabled", () => {
    const info = {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, workspace_sidebar_v2: false },
    };
    const { result, rerender } = renderHook(() => useSessionViewingTarget("conv_1"), {
      wrapper: wrapWithTabs(info, "README.md"),
    });
    expect(result.current.target).toEqual({ kind: "workspace", path: "README.md" });

    rerender();
    act(() => result.current.toggleIncluded());
    expect(result.current.target).toEqual({ kind: "workspace", path: "README.md" });
    expect(result.current.included).toBe(true);
  });

  it("hides the chip and suppresses delivery when the mode cannot be read, then restores the choice", () => {
    const info = {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, workspace_sidebar_v2: true },
    };
    const target = { kind: "workspace", path: "README.md" } as const;
    publishActiveViewingTarget("conv_1", target);
    const { result, rerender } = renderHook(() => useSessionViewingTarget("conv_1"), {
      wrapper: wrapWithTabs(info),
    });
    act(() => result.current.toggleIncluded());
    expect(result.current).toMatchObject({ target, included: true });
    act(() => writeViewingMarkerMode("hidden"));
    expect(result.current.target).toBeNull();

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
    try {
      rerender();
      expect(result.current).toMatchObject({ target: null, included: false });
      expect(readEffectiveViewingTarget("conv_1")).toBeNull();
      expect(readEffectiveViewingTarget("conv_1", { suppressed: false })).toBeNull();
      const base = {
        text: "Review this",
        sendFiles: undefined,
        parts: undefined,
        replyDraft: undefined,
      };
      expect(applyViewingMarkerToOutgoing(base, target)).toEqual({ outgoing: base });
    } finally {
      storage.mockRestore();
    }

    act(() => writeViewingMarkerMode("unchecked"));
    expect(result.current).toMatchObject({ target, included: true });
    expect(readEffectiveViewingTarget("conv_1")).toEqual(target);
  });

  it("does not resurrect a stale tabs target when switching to the classic viewer with null path", async () => {
    const tabsInfo = {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, workspace_sidebar_v2: true },
    };
    const classicInfo = {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, workspace_sidebar_v2: false },
    };
    const { store } = workspaceTabsSession("conv_1");
    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/stale.ts" } }, { opener: "user" });
    });

    let currentInfo = tabsInfo;
    let currentViewingPath: string | null | undefined = null;
    function DynamicWrapper({
      children,
      info,
      viewingPath,
    }: {
      children: ReactNode;
      info: typeof tabsInfo;
      viewingPath: string | null | undefined;
    }) {
      const viewerContext = useMemo(
        () => ({
          openFile: () => {},
          openGithubTab: () => {},
          isChangedPath: () => false,
          conversationId: "conv_1",
          workspaceRoot: "/opt/work/omnigent",
          workspaceHome: "/opt/work",
          viewingFilePath: viewingPath,
        }),
        [viewingPath],
      );
      return (
        <CapabilitiesProvider info={info}>
          <FileViewerContext.Provider value={viewerContext}>{children}</FileViewerContext.Provider>
        </CapabilitiesProvider>
      );
    }

    const { result, rerender } = renderHook(() => useSessionViewingTarget("conv_1"), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <DynamicWrapper info={currentInfo} viewingPath={currentViewingPath}>
          {children}
        </DynamicWrapper>
      ),
    });
    expect(result.current.target).toEqual({ kind: "workspace", path: "src/stale.ts" });

    currentInfo = classicInfo;
    currentViewingPath = null;
    act(() => rerender());
    expect(result.current.target).toBeNull();

    currentViewingPath = "docs/guide.md";
    act(() => rerender());
    expect(result.current.target).toEqual({ kind: "workspace", path: "docs/guide.md" });

    currentViewingPath = null;
    act(() => rerender());
    expect(result.current.target).toBeNull();

    // Also when FileViewerContext moves to another session / classic viewing path
    // becomes undefined, classic mode still never falls back to stale tabs state.
    currentViewingPath = undefined;
    act(() => rerender());
    expect(result.current.target).toBeNull();
  });
});
