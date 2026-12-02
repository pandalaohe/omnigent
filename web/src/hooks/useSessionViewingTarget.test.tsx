import { act, renderHook } from "@testing-library/react";
import { type ReactNode, useMemo } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { resetActiveViewingTargetsForTests } from "@/lib/activeViewingTarget";
import { writeSendViewingMarker } from "@/lib/fileBrowserPreferences";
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

  it("tracks active Files place switches, closing, one-message dismiss, and setting off", async () => {
    const info = {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, workspace_sidebar_v2: true },
    };
    const { store } = workspaceTabsSession("conv_1");

    const { result } = renderHook(() => useSessionViewingTarget("conv_1"), {
      wrapper: wrapWithTabs(info),
    });
    expect(result.current.activeTarget).toBeNull();

    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/first.ts" } }, { opener: "user" });
    });
    expect(result.current.activeTarget).toEqual({ kind: "workspace", path: "src/first.ts" });

    act(() => {
      result.current.dismissForNextMessage();
    });
    expect(result.current.activeTarget).toBeNull();
    act(() => {
      result.current.consumeAfterSend();
    });
    expect(result.current.activeTarget).toEqual({ kind: "workspace", path: "src/first.ts" });

    // Dismissing ✕ keeps the marker hidden even when switching to another file,
    // until consumeAfterSend/claim clears it for the next message.
    act(() => {
      result.current.dismissForNextMessage();
    });
    expect(result.current.activeTarget).toBeNull();
    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/second.ts" } }, { opener: "user" });
    });
    expect(result.current.activeTarget).toBeNull();
    act(() => {
      result.current.consumeAfterSend();
    });
    expect(result.current.activeTarget).toEqual({ kind: "workspace", path: "src/second.ts" });

    await act(async () => {
      await store.open({ place: { kind: "changes" } }, { opener: "user" });
    });
    expect(result.current.activeTarget).toBeNull();

    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/second.ts" } }, { opener: "user" });
    });
    expect(result.current.activeTarget).toEqual({ kind: "workspace", path: "src/second.ts" });

    const selectedId = store.selectedTabId()!;
    await act(async () => {
      await store.navigate(selectedId, { kind: "files" }, { replace: true });
    });
    expect(result.current.activeTarget).toBeNull();

    await act(async () => {
      await store.open({ place: { kind: "files", path: "src/third.ts" } }, { opener: "user" });
    });
    expect(result.current.activeTarget).toEqual({ kind: "workspace", path: "src/third.ts" });
    act(() => {
      writeSendViewingMarker(false);
    });
    expect(result.current.activeTarget).toBeNull();
  });

  it("supports classic file viewer path when tabs sidebar is disabled", () => {
    const info = {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, workspace_sidebar_v2: false },
    };
    const { result, rerender } = renderHook(() => useSessionViewingTarget("conv_1"), {
      wrapper: wrapWithTabs(info, "README.md"),
    });
    expect(result.current.activeTarget).toEqual({ kind: "workspace", path: "README.md" });

    rerender();
    act(() => {
      result.current.dismissForNextMessage();
    });
    expect(result.current.activeTarget).toBeNull();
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
    expect(result.current.activeTarget).toEqual({ kind: "workspace", path: "src/stale.ts" });

    currentInfo = classicInfo;
    currentViewingPath = null;
    act(() => rerender());
    expect(result.current.activeTarget).toBeNull();

    currentViewingPath = "docs/guide.md";
    act(() => rerender());
    expect(result.current.activeTarget).toEqual({ kind: "workspace", path: "docs/guide.md" });

    currentViewingPath = null;
    act(() => rerender());
    expect(result.current.activeTarget).toBeNull();

    // Also when FileViewerContext moves to another session / classic viewing path
    // becomes undefined, classic mode still never falls back to stale tabs state.
    currentViewingPath = undefined;
    act(() => rerender());
    expect(result.current.activeTarget).toBeNull();
  });
});
