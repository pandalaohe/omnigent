// The desktop Workspace rail sizes per content kind and content fit while
// keeping the chat column at or above its configured minimum. This drives the
// real AppShell + resize hook and reads the rendered rail width.

import { useLayoutEffect } from "react";
import { SidebarDataProvider } from "@/hooks/useSidebarData";

import type * as UseTerminalsModule from "@/hooks/useTerminals";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import type * as UseSessionModule from "@/hooks/useSession";
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as UsePullRequestsModule from "@/hooks/usePullRequests";
import type * as UseWorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type * as NativeBridgeModule from "@/lib/nativeBridge";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  readPanelSizePreference,
  writePanelKindWidth,
  writePanelSizePreference,
  writeWideLayoutSetting,
} from "@/lib/panelSizePreferences";
import { writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { emitArtifactOpenRequest } from "@/lib/artifactOpenBus";
import { resetWidthStoreForTesting } from "@/hooks/useResizableInlinePanel";
import { resetSidebarWidthStoreForTesting, useResizableSidebar } from "@/hooks/useResizableSidebar";
import { writeWorkspacePanelDefault } from "@/lib/workspacePanelPreferences";

vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useConversations: vi.fn(),
  useStopSession: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
}));
vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useTerminals: vi.fn(() => ({ terminals: [], isLoading: false, error: null })),
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof UseWorkspaceChangedFilesModule>()),
  useWorkspaceEnvironment: vi.fn(() => ({
    data: { available: true, root: null },
    isLoading: false,
  })),
  useWorkspaceChangedFiles: vi.fn(() => ({
    data: { data: [] },
    isSuccess: true,
    isLoading: false,
  })),
}));
vi.mock("@/hooks/usePullRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof UsePullRequestsModule>()),
  usePullRequestInfo: vi.fn(() => ({ data: undefined, isLoading: true })),
}));
vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: vi.fn(() => ({ children: [], isLoading: false, error: null })),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionModule>()),
  useSession: vi.fn(() => ({
    session: { id: "conv_ws", parentSessionId: null },
    isLoading: false,
    error: null,
  })),
}));
vi.mock("@/hooks/useAgents", () => ({
  useSessionAgent: vi.fn(() => ({ data: undefined })),
  useCreateMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useUpdateMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useDeleteMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
}));
vi.mock("./Sidebar", () => ({
  Sidebar: ({
    open,
    onOpen,
    onClose,
  }: {
    open: boolean;
    onOpen: () => void;
    onClose: () => void;
  }) => (
    <>
      <button type="button" data-testid="sidebar" data-open={open} onClick={() => onOpen()}>
        Reopen left sidebar
      </button>
      <button type="button" onClick={onClose}>
        Close fixture sidebar
      </button>
    </>
  ),
  isMobileViewport: vi.fn(() => false),
}));
vi.mock("./PullRequestPanel", () => ({
  PullRequestPanel: () => <div data-testid="github-panel">Pull request details</div>,
}));
vi.mock("./FilesPanel", () => ({
  FilesPanel: () => <div data-testid="files-panel" />,
}));
vi.mock("./FileViewer", () => ({
  FileViewer: ({
    path,
    onFilePresentationChange,
    onContentFitWidth,
    onCommentsOpenChange,
  }: {
    path: string;
    onFilePresentationChange?: (info: {
      path: string;
      htmlPreview: boolean;
      contentType: string | null;
    }) => void;
    onContentFitWidth?: (width: number | null) => void;
    onCommentsOpenChange?: (open: boolean) => void;
  }) => {
    useLayoutEffect(() => {
      const isHtml = path.endsWith(".html");
      onFilePresentationChange?.({ path, htmlPreview: isHtml, contentType: null });
      onContentFitWidth?.(path.includes("narrow") ? 480 : isHtml ? 1096 : null);
    }, [path, onFilePresentationChange, onContentFitWidth]);
    return (
      <>
        <button type="button" onClick={() => onCommentsOpenChange?.(true)}>
          Show fixture comments
        </button>
        <button type="button" onClick={() => onCommentsOpenChange?.(false)}>
          Hide fixture comments
        </button>
      </>
    );
  },
}));
vi.mock("./InlineTerminalsSection", () => ({
  InlineTerminalsSection: () => <div data-testid="inline-terminals-section" />,
}));
vi.mock("./FilesPanelDrawer", () => ({
  FilesPanelDrawer: () => <div data-testid="files-panel-drawer" />,
}));
vi.mock("./TerminalsPanel", () => ({
  TerminalsPanel: () => <div data-testid="terminals-panel" />,
}));
vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<typeof NativeBridgeModule>()),
  supportsBrowser: () => true,
}));
vi.mock("@/components/BrowserPane/BrowserPane", () => ({
  BrowserPane: () => <div data-testid="browser-pane" />,
}));

import { AppShell } from "./AppShell";
import { useFileViewer } from "./FileViewerContext";
import { isMobileViewport } from "./Sidebar";
import { DESKTOP_VIEWPORT_QUERY, MOBILE_BREAKPOINT_PX } from "@/hooks/useIsMobileViewport";
import { usePullRequestInfo } from "@/hooks/usePullRequests";
import { useConversations } from "@/hooks/useConversations";

const usePullRequestInfoMock = vi.mocked(usePullRequestInfo);
const originalInnerWidth = window.innerWidth;
const realMatchMedia = window.matchMedia;

function setInnerWidth(px: number): void {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: px });
}

function FileOpenProbe() {
  const openFile = useFileViewer();
  const navigate = useNavigate();
  const { width } = useResizableSidebar();
  return (
    <>
      <button type="button" onClick={() => openFile?.("README.md")}>
        Open file
      </button>
      <button type="button" onClick={() => openFile?.("report.html")}>
        Open HTML
      </button>
      <button type="button" onClick={() => openFile?.("report-2.html")}>
        Open HTML 2
      </button>
      <button type="button" onClick={() => openFile?.("narrow.html")}>
        Open narrow HTML
      </button>
      <span data-testid="sidebar-width">{width}</span>
      <button type="button" onClick={() => navigate("/c/conv_other")}>
        Other session
      </button>
      <button type="button" onClick={() => navigate("/c/conv_ws")}>
        First session
      </button>
      <button type="button" onClick={() => navigate("/")}>
        Leave session
      </button>
    </>
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  setInnerWidth(originalInnerWidth);
  window.matchMedia = realMatchMedia;
});

beforeEach(() => {
  localStorage.clear();
  resetWidthStoreForTesting();
  resetSidebarWidthStoreForTesting();
  writeWorkspacePanelDefault("open");
  sessionStorage.clear();
  setInnerWidth(2000);
  window.matchMedia = ((query: string) => ({
    matches: query === DESKTOP_VIEWPORT_QUERY,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
  vi.mocked(isMobileViewport).mockReturnValue(false);
  usePullRequestInfoMock.mockReset();
  usePullRequestInfoMock.mockReturnValue({ data: undefined, isLoading: true } as ReturnType<
    typeof usePullRequestInfo
  >);
  vi.mocked(useConversations).mockReset();
  vi.mocked(useConversations).mockReturnValue({
    data: {
      pages: [
        {
          data: [
            {
              id: "conv_ws",
              object: "conversation" as const,
              title: null,
              created_at: 0,
              updated_at: 0,
              labels: {},
              permission_level: null,
              host_id: null,
              runner_id: null,
            },
          ],
          first_id: null,
          last_id: null,
          has_more: false,
        },
      ],
      pageParams: [undefined],
    },
  } as never);
});

function renderShell(initialEntry = "/c/conv_ws") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <SidebarDataProvider>
        <TooltipProvider>
          <MemoryRouter initialEntries={[initialEntry]}>
            <Routes>
              <Route element={<AppShell />}>
                <Route path="c/:conversationId" element={<FileOpenProbe />} />
                <Route index element={<div>Home</div>} />
              </Route>
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </SidebarDataProvider>
    </QueryClientProvider>,
  );
}

const rail = () => screen.getByRole("complementary", { name: "Workspace" });

function resizeWindow(width: number) {
  act(() => {
    setInnerWidth(width);
    window.dispatchEvent(new Event("resize"));
  });
}

const nextFrame = () =>
  act(
    () =>
      new Promise<void>((resolve) => {
        requestAnimationFrame(() => resolve());
      }),
  );

function mockWindowFit() {
  const fit = vi.fn<(need: number, options?: { animate?: boolean }) => void>();
  const release = vi.fn();
  const cancelPendingFit = vi.fn();
  let onTarget: ((width: number) => void) | undefined;
  vi.stubGlobal("omnigentDesktop", {
    kind: "electron",
    rightSidebarWindow: {
      getWidensWindow: async () => true,
      setWidensWindow: async () => true,
      opened: vi.fn(),
      closed: vi.fn(),
      fit,
      release,
      cancelPendingFit,
      onFitTarget(callback: (width: number) => void) {
        onTarget = callback;
        return () => {
          onTarget = undefined;
        };
      },
    },
  });
  return { fit, release, cancelPendingFit, target: (width: number) => onTarget?.(width) };
}

function selectTab(name: RegExp) {
  const tab = screen.getByRole("tab", { name });
  fireEvent.pointerDown(tab, { button: 0 });
  fireEvent.mouseDown(tab, { button: 0 });
  fireEvent.mouseUp(tab, { button: 0 });
  fireEvent.click(tab);
}

describe("Workspace rail content width", () => {
  it.each([false, true])(
    "keeps the expanded rail minimum on window shrink (manual: %s)",
    (manual) => {
      writePanelSizePreference("sidebarWidthPx", 500);
      resetSidebarWidthStoreForTesting();
      renderShell();
      fireEvent.click(screen.getByRole("button", { name: "Open file" }));
      if (manual)
        fireEvent.keyDown(screen.getByRole("separator", { name: "Resize panel" }), {
          key: "ArrowRight",
        });
      resizeWindow(1200);
      expect(rail().style.width).toBe("240px");
    },
  );

  it("applies a remembered narrow width only when it leaves room for the chat minimum", () => {
    writePanelKindWidth("subagents", 960);
    renderShell();
    selectTab(/^Agents/);
    resizeWindow(1280);
    expect(rail().style.width).toBe("240px");
    resizeWindow(2400);
    expect(rail().style.width).toBe("960px");
  });

  it("caps a recalled wide drag without replacing the stored choice", () => {
    setInnerWidth(1500);
    writePanelSizePreference("widePanelDragWidthPx", 1200);
    writeWideLayoutSetting("rememberWidePanelDrag", true);
    renderShell("/c/conv_ws?file=report.html");
    expect(rail().style.width).toBe("297px");
    resizeWindow(2600);
    expect(rail().style.width).toBe("1200px");
    expect(readPanelSizePreference("widePanelDragWidthPx")).toBe(1200);
  });

  it("preserves the width when moving from file comments to a browser tab", () => {
    setInnerWidth(1600);
    writeSessionWorkspaceState("conv_ws", {
      openBrowsers: ["browser-one"],
      selectedBrowserId: "browser-one",
    });
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
    fireEvent.click(screen.getByRole("button", { name: "Show fixture comments" }));
    expect(rail().style.width).toBe("720px");
    selectTab(/^Browser/);
    expect(rail().style.width).toBe("720px");
  });

  it("returns to automatic width when comments are closed on the same file", () => {
    setInnerWidth(1600);
    renderShell("/c/conv_ws?file=report.html");
    fireEvent.click(screen.getByRole("button", { name: "Show fixture comments" }));
    expect(rail().style.width).toBe("720px");
    fireEvent.click(screen.getByRole("button", { name: "Hide fixture comments" }));
    expect(rail().style.width).toBe("397px");
  });

  it("skips fit once the window has room and rechecks changed layout preferences", async () => {
    setInnerWidth(1400);
    const { fit, cancelPendingFit } = mockWindowFit();
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
    await nextFrame();
    expect(fit.mock.calls.map(([need]) => need)).toEqual([1443]);
    cancelPendingFit.mockClear();
    resizeWindow(2000);
    fireEvent.click(screen.getByRole("button", { name: "Show fixture comments" }));
    await nextFrame();
    expect(fit).toHaveBeenCalledTimes(1);
    expect(cancelPendingFit).toHaveBeenCalledTimes(1);
    act(() => writePanelSizePreference("inlinePanelChatReserveWidthPx", 1100));
    await nextFrame();
    expect(fit.mock.calls.map(([need]) => need)).toEqual([1443, 2148]);
    act(() => writeWideLayoutSetting("collapseSidebarForWideContent", true));
    await nextFrame();
    resizeWindow(2050);
    act(() => writeWideLayoutSetting("collapseSidebarForWideContent", false));
    await nextFrame();
    expect(fit.mock.calls.map(([need]) => need)).toEqual([1443, 2148, 2148]);
  });

  it("keeps a recalled rail width through Electron fit and anchors it on later manual resize", async () => {
    setInnerWidth(1400);
    writeWideLayoutSetting("rememberWidePanelDrag", true);
    writePanelSizePreference("widePanelDragWidthPx", 330);
    const { fit, target } = mockWindowFit();
    fit.mockImplementation((need) => {
      target(need);
      resizeWindow(need);
    });
    renderShell("/c/conv_ws?file=report.html");
    await nextFrame();
    expect(rail().style.width).toBe("240px");
    resizeWindow(window.innerWidth + 100);
    expect(rail().style.width).toBe("330px");
    resizeWindow(window.innerWidth + 100);
    expect(rail().style.width).toBe("430px");
  });

  it("releases a requested fit when leaving a session", async () => {
    setInnerWidth(1400);
    const { fit, release } = mockWindowFit();
    renderShell("/c/conv_ws?file=report.html");
    await nextFrame();
    expect(fit).toHaveBeenCalledTimes(1);
    release.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Leave session" }));
    await nextFrame();
    expect(release).toHaveBeenCalledTimes(1);
  });

  it("releases native ownership after reloading a file in an already fitted window", async () => {
    setInnerWidth(1443);
    const { fit, release } = mockWindowFit();
    renderShell("/c/conv_ws?file=report.html");
    await nextFrame();
    expect(fit).not.toHaveBeenCalled();
    release.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Leave session" }));
    await nextFrame();
    expect(release).toHaveBeenCalledTimes(1);
  });

  it("releases again when a reopened file had canceled a deferred native release", async () => {
    setInnerWidth(1443);
    const { fit, release, cancelPendingFit } = mockWindowFit();
    renderShell("/c/conv_ws?file=report.html");
    await nextFrame();
    selectTab(/^Agents/);
    await nextFrame();
    expect(release).toHaveBeenCalledTimes(1);
    cancelPendingFit.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
    await nextFrame();
    expect(fit).not.toHaveBeenCalled();
    expect(cancelPendingFit).toHaveBeenCalledTimes(1);
    selectTab(/^Agents/);
    await nextFrame();
    expect(release).toHaveBeenCalledTimes(2);
  });

  it("cancels deferred window growth on entering Workspace full screen", async () => {
    setInnerWidth(1920);
    const { fit, release, cancelPendingFit } = mockWindowFit();
    renderShell("/c/conv_ws?file=report.html");
    await nextFrame();
    fireEvent.click(screen.getByRole("button", { name: "Show fixture comments" }));
    await nextFrame();
    expect(fit.mock.calls[0]?.[0]).toBe(1923);
    cancelPendingFit.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    await nextFrame();
    expect(cancelPendingFit).toHaveBeenCalledExactlyOnceWith(true);
    expect(release).not.toHaveBeenCalled();
  });

  it("reopens the left sidebar instantly with reduced motion after wide opening has settled", async () => {
    writeWideLayoutSetting("collapseSidebarForWideContent", true);
    const matchMedia = window.matchMedia;
    window.matchMedia = (query) => ({
      ...matchMedia(query),
      matches: query === "(prefers-reduced-motion: reduce)" || matchMedia(query).matches,
    });
    renderShell("/c/conv_ws?file=report.html");
    await act(
      () =>
        new Promise<void>((resolve) => {
          window.setTimeout(resolve, 180);
        }),
    );
    const shell = rail().closest(".app-shell");
    expect(shell).not.toHaveAttribute("data-wide-panel-motion");
    fireEvent.click(screen.getByRole("button", { name: "Reopen left sidebar" }));
    expect(shell).toHaveAttribute("data-wide-panel-motion", "instant");
  });

  it("disables native fit animation at startup and marks live collapse changes", async () => {
    setInnerWidth(1400);
    const { fit } = mockWindowFit();
    renderShell("/c/conv_ws?file=report.html");
    await nextFrame();
    expect(fit.mock.calls[0]?.[1]).toMatchObject({ animate: false });
    await nextFrame();
    act(() => writeWideLayoutSetting("collapseSidebarForWideContent", true));
    expect(rail().closest(".app-shell")).toHaveAttribute("data-wide-panel-motion", "animate");
  });

  it("uses instant motion for a live layout change when reduced motion is requested", async () => {
    setInnerWidth(1400);
    writeWideLayoutSetting("collapseSidebarForWideContent", true);
    const matchMedia = window.matchMedia;
    window.matchMedia = (query) => ({
      ...matchMedia(query),
      matches: query === "(prefers-reduced-motion: reduce)" || matchMedia(query).matches,
    });
    const { fit } = mockWindowFit();
    renderShell("/c/conv_ws?file=report.html");
    await nextFrame();
    await nextFrame();
    expect(fit).not.toHaveBeenCalled();
    act(() => writeWideLayoutSetting("collapseSidebarForWideContent", false));
    expect(rail().closest(".app-shell")).toHaveAttribute("data-wide-panel-motion", "instant");
    await nextFrame();
    expect(fit).toHaveBeenCalledExactlyOnceWith(1443, { growOnly: true, animate: false });
  });
  it("fills spare width on the first file open and keeps it across wide tabs", () => {
    setInnerWidth(2400);
    writePanelKindWidth("file", 500);
    renderShell();

    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(rail().style.width).toBe("1197px");
    fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
    expect(rail().style.width).toBe("1197px");
  });

  it("expands for an agent open_in_panel request from the current session", () => {
    setInnerWidth(2400);
    writeSessionWorkspaceState("conv_ws", { open: false, rightRailTab: "subagents" });
    renderShell();
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    act(() => {
      emitArtifactOpenRequest(
        { type: "artifact_open_request", path: "reports/index.html", base: "workspace" },
        "conv_ws",
      );
    });
    expect(rail().style.width).toBe("1197px");
  });

  it("lays out a file on the initial route without motion and animates a later transition", async () => {
    const { unmount } = renderShell("/c/conv_ws?file=report.html&preview=1");
    expect(rail().style.width).toBe("797px");
    expect(rail().closest(".app-shell")).not.toHaveAttribute("data-wide-panel-motion", "animate");
    unmount();

    renderShell();
    selectTab(/^Agents/);
    await act(
      () =>
        new Promise<void>((resolve) => {
          requestAnimationFrame(() => {
            requestAnimationFrame(() => resolve());
          });
        }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(rail().closest(".app-shell")).toHaveAttribute("data-wide-panel-motion", "animate");
  });

  it("keeps a default manual resize until the next narrow-to-wide transition", () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    const handle = screen.getByRole("separator", { name: "Resize panel" });
    fireEvent.keyDown(handle, { key: "ArrowRight" });
    expect(rail().style.width).toBe("777px");
    fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
    expect(rail().style.width).toBe("777px");
    selectTab(/^Agents/);
    expect(rail().style.width).toBe("600px");
    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(rail().style.width).toBe("797px");
  });

  it.each([true, false])(
    "fits only the wide layout and releases on restore (fit protocol: %s)",
    async (hasFit) => {
      setInnerWidth(1400);
      const fit = vi.fn();
      const release = vi.fn();
      const opened = vi.fn();
      const closed = vi.fn();
      const w = window as unknown as Record<string, unknown>;
      const prevDesktop = w.omnigentDesktop;
      w.omnigentDesktop = {
        kind: "electron",
        rightSidebarWindow: {
          getWidensWindow: async () => true,
          setWidensWindow: async () => true,
          opened,
          closed,
          ...(hasFit ? { fit, release } : {}),
        },
      };
      const flush = () =>
        act(
          () =>
            new Promise<void>((resolve) => {
              requestAnimationFrame(() => resolve());
            }),
        );
      try {
        writePanelKindWidth("subagents", 530);
        writeSessionWorkspaceState("conv_ws", { rightRailTab: "subagents" });
        renderShell();
        await flush();
        const request = hasFit ? fit : opened;
        const restore = hasFit ? release : closed;
        expect(request).not.toHaveBeenCalled();
        restore.mockClear();

        fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
        await flush();
        expect(rail().style.width).toBe("240px");
        expect(request).toHaveBeenCalledTimes(1);
        expect(request.mock.calls[0]?.[0]).toBe(hasFit ? 1443 : 43);

        fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
        await flush();
        expect(request).toHaveBeenCalledTimes(1);
        fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
        await flush();
        expect(restore).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
        resizeWindow(1443);

        selectTab(/^Agents/);
        await flush();
        expect(rail().style.width).toBe("240px");
        expect(restore).toHaveBeenCalledTimes(1);
      } finally {
        w.omnigentDesktop = prevDesktop;
      }
    },
  );

  it("restores the left sidebar and narrow width when another session shows a narrow tab", () => {
    writeWideLayoutSetting("collapseSidebarForWideContent", true);
    writePanelKindWidth("subagents", 510);
    writeSessionWorkspaceState("conv_other", { rightRailTab: "subagents" });
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    expect(rail().style.width).toBe("1117px");

    fireEvent.click(screen.getByRole("button", { name: "Other session" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    expect(rail().style.width).toBe("510px");
    fireEvent.click(screen.getByRole("button", { name: "First session" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    expect(rail().style.width).toBe("1117px");
  });

  it("honors reopening the left sidebar during a wide episode and restores it on close", () => {
    writeWideLayoutSetting("collapseSidebarForWideContent", true);
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    fireEvent.click(screen.getByRole("button", { name: "Reopen left sidebar" }));
    expect(rail().style.width).toBe("797px");
    fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("restores the pre-expansion left sidebar after closing it for a wide episode", () => {
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    fireEvent.click(screen.getByRole("button", { name: "Close fixture sidebar" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    selectTab(/^Agents/);
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("remembers a splitter drag from a fitted file for the next wide open", () => {
    writeWideLayoutSetting("rememberWidePanelDrag", true);
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
    const handle = screen.getByRole("separator", { name: "Resize panel" });
    fireEvent.mouseDown(handle, { clientX: 1203 });
    fireEvent.mouseMove(window, { clientX: 1300 });
    fireEvent.mouseUp(window, { clientX: 1300 });
    expect(rail().style.width).toBe("700px");
    expect(readPanelSizePreference("widePanelDragWidthPx")).toBe(700);
    selectTab(/^Agents/);
    expect(rail().style.width).toBe("600px");
    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(rail().style.width).toBe("700px");
  });

  it.each([
    [1920, "757px"],
    [1440, "277px"],
  ])("sizes browser tabs at a %i px viewport respecting chat minimum", (viewport, expected) => {
    setInnerWidth(viewport);
    writePanelSizePreference("sidebarWidthPx", 280);
    writePanelSizePreference("inlinePanelWidthPx", 420);
    resetSidebarWidthStoreForTesting();
    resetWidthStoreForTesting();
    writeSessionWorkspaceState("conv_ws", {
      rightRailTab: "browser",
      openBrowsers: ["browser-one", "browser-two"],
      selectedBrowserId: "browser-one",
    });
    renderShell();
    expect(rail().style.width).toBe(expected);
    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("280");
    const handle = screen.getByRole("separator", { name: "Resize panel" });
    fireEvent.keyDown(handle, { key: "ArrowRight" });
    const draggedWidth = viewport === 1920 ? "737px" : "257px";
    expect(rail().style.width).toBe(draggedWidth);
    expect(readPanelSizePreference("widePanelDragWidthPx")).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "Browser 2" }));
    fireEvent.click(screen.getByRole("tab", { name: "Browser 1" }));
    expect(rail().style.width).toBe(draggedWidth);
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(rail().style.width).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
    expect(rail().style.width).toBe(draggedWidth);
  });

  it("widens for an opened file and returns to the normal width on another tab", () => {
    renderShell();

    expect(rail().style.width).toBe("600px");
    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("320");
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(rail().style.width).toBe("797px");
    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("320");
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBeNull();

    selectTab(/^Agents/);
    expect(rail().style.width).toBe("600px");
    expect(screen.getByTestId("sidebar-width")).toHaveTextContent("320");
    expect(readPanelSizePreference("sidebarWidthPx")).toBeNull();
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBeNull();
  });

  it("drops the inline width while maximized and restores it on exit", () => {
    renderShell();

    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(rail().style.width).toBe("797px");

    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(rail().style.width).toBe("");
    expect(rail()).toHaveAttribute("data-maximized");

    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
    expect(rail().style.width).toBe("797px");
  });

  it("leaves the phone layout's rail width alone for browsers and files", () => {
    window.matchMedia = ((query: string) => ({
      matches: query === `(max-width: ${MOBILE_BREAKPOINT_PX - 0.02}px)`,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    })) as typeof window.matchMedia;
    vi.mocked(isMobileViewport).mockReturnValue(true);
    writeSessionWorkspaceState("conv_ws", {
      rightRailTab: "browser",
      openBrowsers: ["browser-one"],
      selectedBrowserId: "browser-one",
    });

    renderShell();
    const phoneRail = () => screen.getByRole("complementary", { name: "Workspace", hidden: true });
    expect(phoneRail().style.width).toBe("600px");

    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(phoneRail().style.width).toBe("600px");
  });

  it("keeps middle width locked during wide-content resize and restores remembered narrow width on close", () => {
    setInnerWidth(2000);
    writePanelKindWidth("subagents", 540);
    resetWidthStoreForTesting();
    writeSessionWorkspaceState("conv_ws", { rightRailTab: "subagents" });

    renderShell();
    expect(rail().style.width).toBe("540px");

    // Open HTML (fitWidth 1096): clamped against default Cmin = 875 -> 797px.
    fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
    expect(rail().style.width).toBe("797px");

    // Growing window adds 100% of delta to the right panel.
    act(() => {
      setInnerWidth(2300);
      window.dispatchEvent(new Event("resize"));
    });
    expect(rail().style.width).toBe("1097px");

    // Shrinking window removes 100% of delta from the right panel (to 1800 -> 597px).
    act(() => {
      setInnerWidth(1800);
      window.dispatchEvent(new Event("resize"));
    });
    expect(rail().style.width).toBe("597px");

    // Closing wide content back to Agents returns rail to remembered 540px.
    selectTab(/^Agents/);
    expect(rail().style.width).toBe("540px");
  });

  it("clears the wide-content resize lock when the workspace rail collapses", () => {
    setInnerWidth(2000);
    renderShell();

    fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
    expect(rail().style.width).toBe("797px");

    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
    act(() => {
      setInnerWidth(2600);
      window.dispatchEvent(new Event("resize"));
    });
    fireEvent.click(screen.getByRole("button", { name: "Expand right panel" }));
    expect(rail().style.width).toBe("1397px");
  });
});
