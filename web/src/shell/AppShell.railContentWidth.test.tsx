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
  readPanelKindWidth,
  readPanelSizePreference,
  writePanelKindWidth,
  writePanelSizePreference,
} from "@/lib/panelSizePreferences";
import { setWidenWindowForRightSidebar } from "@/lib/nativeBridge";
import { writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { resetWidthStoreForTesting } from "@/hooks/useResizableInlinePanel";
import { resetSidebarWidthStoreForTesting, useResizableSidebar } from "@/hooks/useResizableSidebar";
import {
  writeWidenWorkspaceForContent,
  writeWorkspacePanelDefault,
} from "@/lib/workspacePanelPreferences";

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
  Sidebar: () => <div data-testid="sidebar" />,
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
  }: {
    path: string;
    onFilePresentationChange?: (info: {
      path: string;
      htmlPreview: boolean;
      contentType: string | null;
    }) => void;
    onContentFitWidth?: (width: number | null) => void;
  }) => {
    useLayoutEffect(() => {
      const isHtml = path.endsWith(".html");
      onFilePresentationChange?.({ path, htmlPreview: isHtml, contentType: null });
      onContentFitWidth?.(path.includes("narrow") ? 480 : isHtml ? 1096 : null);
    }, [path, onFilePresentationChange, onContentFitWidth]);
    return <div data-testid="file-viewer" />;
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
    </>
  );
}

afterEach(() => {
  cleanup();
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

function renderShell() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <SidebarDataProvider>
        <TooltipProvider>
          <MemoryRouter initialEntries={["/c/conv_ws"]}>
            <Routes>
              <Route element={<AppShell />}>
                <Route path="c/:conversationId" element={<FileOpenProbe />} />
              </Route>
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </SidebarDataProvider>
    </QueryClientProvider>,
  );
}

const rail = () => screen.getByRole("complementary", { name: "Workspace" });

function selectTab(name: RegExp) {
  const tab = screen.getByRole("tab", { name });
  fireEvent.pointerDown(tab, { button: 0 });
  fireEvent.mouseDown(tab, { button: 0 });
  fireEvent.mouseUp(tab, { button: 0 });
  fireEvent.click(tab);
}

describe("Workspace rail content width", () => {
  it("sizes Agents 700 -> HTML fit 1096 -> back to Agents 700 and sends fit/release (none while maximized or pending)", async () => {
    setInnerWidth(2100);
    const fit = vi.fn();
    const release = vi.fn();
    const w = window as unknown as {
      omnigentDesktop?: {
        rightSidebarWindow?: {
          getWidensWindow: () => Promise<boolean>;
          setWidensWindow: (enabled: boolean) => Promise<boolean>;
          opened: (width: number) => void;
          closed: () => void;
          fit: (need: number) => void;
          release: () => void;
        };
      };
    };
    const prevDesktop = w.omnigentDesktop;
    (w as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow: {
        getWidensWindow: async () => true,
        setWidensWindow: async () => true,
        opened: vi.fn(),
        closed: vi.fn(),
        fit,
        release,
      },
    };
    const flushFrame = () =>
      act(
        () =>
          new Promise<void>((resolve) => {
            requestAnimationFrame(() => resolve());
          }),
      );
    try {
      writePanelKindWidth("subagents", 700);
      writeSessionWorkspaceState("conv_ws", { rightRailTab: "subagents" });
      renderShell();
      await flushFrame();

      expect(rail().style.width).toBe("700px");
      // 320 sidebar + 8 gap + 900 Cpref + 700 Agents = 1928
      expect(fit).toHaveBeenLastCalledWith(1928);

      fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
      await flushFrame();
      // A = 2100 - 320 - 8 = 1772; A - Cmin(875) = 897 < 1096 -> panel takes 897.
      expect(rail().style.width).toBe("897px");
      // 320 + 8 + 900 + 1096 = 2324
      expect(fit).toHaveBeenLastCalledWith(2324);

      // Maximizing holds the window: neither fit nor release is sent.
      const fitCountBeforeMax = fit.mock.calls.length;
      const releaseCountBeforeMax = release.mock.calls.length;
      fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
      await flushFrame();
      expect(fit).toHaveBeenCalledTimes(fitCountBeforeMax);
      expect(release).toHaveBeenCalledTimes(releaseCountBeforeMax);

      fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
      await flushFrame();

      // Returning to Agents sends fit(1928) again.
      selectTab(/^Agents/);
      await flushFrame();
      expect(rail().style.width).toBe("700px");
      expect(fit).toHaveBeenLastCalledWith(1928);

      // Collapsing the rail sends release().
      fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
      await flushFrame();
      expect(release).toHaveBeenCalledTimes(1);

      // Reopen on Agents, toggle setting on -> invalidates dedup and re-sends fit(1928).
      fireEvent.click(screen.getByRole("button", { name: "Expand right panel" }));
      await flushFrame();
      const fitCountBeforeToggle = fit.mock.calls.length;
      await act(async () => {
        await setWidenWindowForRightSidebar(true);
      });
      await flushFrame();
      expect(fit).toHaveBeenCalledTimes(fitCountBeforeToggle + 1);
      expect(fit).toHaveBeenLastCalledWith(1928);

      // F3 session switch follows the new session's content width with a fresh fit().
      writePanelKindWidth("files", 800);
      writeSessionWorkspaceState("conv_other", { rightRailTab: "files" });
      fireEvent.click(screen.getByRole("button", { name: "Other session" }));
      await flushFrame();
      // 320 + 8 + 900 + 800 = 2028
      expect(fit).toHaveBeenLastCalledWith(2028);
    } finally {
      w.omnigentDesktop = prevDesktop;
    }
  });

  it("falls back to legacy opened/closed/reset calls on an older desktop shell without fit/release", async () => {
    setInnerWidth(1920);
    const opened = vi.fn();
    const closed = vi.fn();
    const reset = vi.fn();
    const w = window as unknown as Record<string, unknown>;
    const prevDesktop = w.omnigentDesktop;
    w.omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow: {
        getWidensWindow: async () => true,
        setWidensWindow: async () => true,
        opened,
        closed,
        reset,
      },
    };
    try {
      writePanelKindWidth("subagents", 700);
      writeSessionWorkspaceState("conv_ws", { open: true, rightRailTab: "subagents" });
      renderShell();
      fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
      expect(closed).toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Expand right panel" }));
      // Legacy shells widen by the legacy normal width (widthInWiderWindow).
      expect(opened).toHaveBeenCalledWith(600);
      fireEvent.click(screen.getByRole("button", { name: "Other session" }));
      expect(reset).toHaveBeenCalled();
    } finally {
      w.omnigentDesktop = prevDesktop;
    }
  });

  it("restores browser widths across real session navigation without pruning incoming tabs", () => {
    setInnerWidth(1920);
    writePanelSizePreference("sidebarWidthPx", 280);
    writePanelSizePreference("inlinePanelWidthPx", 420);
    resetSidebarWidthStoreForTesting();
    resetWidthStoreForTesting();
    writeSessionWorkspaceState("conv_ws", {
      rightRailTab: "browser",
      openBrowsers: ["browser-first"],
      selectedBrowserId: "browser-first",
    });
    writeSessionWorkspaceState("conv_other", {
      rightRailTab: "browser",
      openBrowsers: ["browser-other"],
      selectedBrowserId: "browser-other",
    });
    renderShell();
    const narrow = () =>
      fireEvent.keyDown(screen.getByRole("separator", { name: "Resize panel" }), {
        key: "ArrowRight",
      });
    narrow();
    expect(rail().style.width).toBe("737px");
    fireEvent.click(screen.getByRole("button", { name: "Other session" }));
    narrow();
    narrow();
    expect(rail().style.width).toBe("697px");
    fireEvent.click(screen.getByRole("button", { name: "First session" }));
    expect(rail().style.width).toBe("737px");
    fireEvent.click(screen.getByRole("button", { name: "Other session" }));
    expect(rail().style.width).toBe("697px");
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
    expect(readPanelKindWidth("browser")).toBe(viewport === 1920 ? 737 : 257);
    fireEvent.click(screen.getByRole("tab", { name: "Browser 2" }));
    fireEvent.keyDown(handle, { key: "ArrowRight" });
    fireEvent.click(screen.getByRole("tab", { name: "Browser 1" }));
    expect(rail().style.width).toBe(draggedWidth);
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(rail().style.width).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
    expect(rail().style.width).toBe(draggedWidth);
    act(() => writeWidenWorkspaceForContent(false));
    expect(rail().style.width).toBe("420px");
    act(() => writeWidenWorkspaceForContent(true));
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

  it("keeps the normal width for an opened file when the setting is off", () => {
    writeWidenWorkspaceForContent(false);

    renderShell();

    fireEvent.click(screen.getByRole("button", { name: "Open file" }));
    expect(rail().style.width).toBe("600px");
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

  it("lets programmatic desktop fit reach Cpref before locking middle on subsequent user resize", async () => {
    setInnerWidth(1400);
    const fitListeners: ((targetInnerCssPx: number) => void)[] = [];
    const w = window as unknown as { omnigentDesktop?: Record<string, unknown> };
    const prevDesktop = w.omnigentDesktop;
    w.omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow: {
        getWidensWindow: async () => true,
        setWidensWindow: async () => true,
        opened: vi.fn(),
        closed: vi.fn(),
        fit: vi.fn(),
        release: vi.fn(),
        onFitTarget: (cb: (targetInnerCssPx: number) => void) => {
          fitListeners.push(cb);
          return () => {};
        },
      },
    };
    try {
      renderShell();
      fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
      // Initial 1400px window (320 sidebar): A = 1072, P stops at Pmin 240 while M = 832.
      expect(rail().style.width).toBe("240px");

      // Desktop fit grows window toward Cpref(900) + HTML(1096) -> 2324.
      act(() => {
        fitListeners.forEach((cb) => cb(2324));
        setInnerWidth(2324);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("1096px");

      // User window resize afterward locks middle at 900 and grows only the rail.
      act(() => {
        setInnerWidth(2524);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("1296px");
    } finally {
      w.omnigentDesktop = prevDesktop;
    }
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
    // Reopened rail starts from desired fitWidth (1096px) rather than a phantom 875-locked 1397px.
    expect(rail().style.width).toBe("1096px");
  });

  it("preserves preferred auto sizing on older fit-capable shells without onFitTarget and locks post-fit manual resizes", async () => {
    setInnerWidth(1400);
    writePanelSizePreference("chatPreferredWidthPx", 1200);
    resetWidthStoreForTesting();
    const fit = vi.fn();
    const w = window as unknown as { omnigentDesktop?: Record<string, unknown> };
    const prevDesktop = w.omnigentDesktop;
    w.omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow: {
        getWidensWindow: async () => true,
        setWidensWindow: async () => true,
        opened: vi.fn(),
        closed: vi.fn(),
        fit,
        release: vi.fn(),
      },
    };
    const flushFrame = () =>
      act(
        () =>
          new Promise<void>((resolve) => {
            requestAnimationFrame(() => resolve());
          }),
      );
    try {
      renderShell();
      await act(async () => {
        await Promise.resolve();
      });
      fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
      await flushFrame();
      expect(fit).toHaveBeenLastCalledWith(2624);
      act(() => {
        setInnerWidth(2624);
        window.dispatchEvent(new Event("resize"));
      });
      // Preserves LAY-001 preferred auto split (1096 rail / 1200 middle) without locking 832.
      expect(rail().style.width).toBe("1096px");

      // Subsequent manual window resizes lock the middle column (1200) and move only the rail.
      act(() => {
        setInnerWidth(2824);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("1296px");

      // Switching to another same-width HTML item deduplicates native fit(2624) without renewing a target.
      const callsBefore = fit.mock.calls.length;
      fireEvent.click(screen.getByRole("button", { name: "Open HTML 2" }));
      await flushFrame();
      expect(fit).toHaveBeenCalledTimes(callsBefore);
      expect(rail().style.width).toBe("1096px");
      act(() => {
        setInnerWidth(2724);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("996px");

      // Legacy fit clamping at baseWidth (1708 requested, settled at 1800) expires after settling so manual shrink locks middle.
      fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
      await flushFrame();
      expect(fit).toHaveBeenLastCalledWith(2008);
      act(() => {
        setInnerWidth(2100);
        window.dispatchEvent(new Event("resize"));
      });
      await act(
        () =>
          new Promise<void>((resolve) => {
            setTimeout(resolve, 350);
          }),
      );
      act(() => {
        setInnerWidth(2050);
        window.dispatchEvent(new Event("resize"));
      });
      // Middle stays locked at its 2100-settled width (2100 - 320 - 8 - 480 = 1292), so 50px comes off rail (480 -> 430).
      expect(rail().style.width).toBe("430px");
    } finally {
      w.omnigentDesktop = prevDesktop;
    }
  });

  it("does not arm a shrinking legacy fit target when no prior fit widened the window", async () => {
    setInnerWidth(2824);
    writePanelSizePreference("chatPreferredWidthPx", 1200);
    resetWidthStoreForTesting();
    const fit = vi.fn();
    const w = window as unknown as { omnigentDesktop?: Record<string, unknown> };
    const prevDesktop = w.omnigentDesktop;
    w.omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow: {
        getWidensWindow: async () => true,
        setWidensWindow: async () => true,
        opened: vi.fn(),
        closed: vi.fn(),
        fit,
        release: vi.fn(),
      },
    };
    const flushFrame = () =>
      act(
        () =>
          new Promise<void>((resolve) => {
            requestAnimationFrame(() => resolve());
          }),
      );
    try {
      renderShell();
      await act(async () => {
        await Promise.resolve();
      });
      // Initial HTML fit need (2624) <= 2824: native fit declines, no prior legacy growth recorded.
      fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
      await flushFrame();
      expect(fit).toHaveBeenLastCalledWith(2624);

      // Switching to narrow HTML (need 2008 <= 2824) also leaves the window unchanged -> no shrink target.
      fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
      await flushFrame();
      expect(fit).toHaveBeenLastCalledWith(2008);
      expect(rail().style.width).toBe("480px");

      // Immediate manual shrink (within 300ms) shrinks only the rail (480 -> 380) and locks middle.
      act(() => {
        setInnerWidth(2724);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("380px");
    } finally {
      w.omnigentDesktop = prevDesktop;
    }
  });

  it("preserves confirmed legacy growth across same-origin reloads and clears it on release", async () => {
    setInnerWidth(1400);
    writePanelSizePreference("chatPreferredWidthPx", 1200);
    resetWidthStoreForTesting();
    const fit = vi.fn();
    const release = vi.fn();
    const w = window as unknown as { omnigentDesktop?: Record<string, unknown> };
    const prevDesktop = w.omnigentDesktop;
    w.omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow: {
        getWidensWindow: async () => true,
        setWidensWindow: async () => true,
        opened: vi.fn(),
        closed: vi.fn(),
        fit,
        release,
      },
    };
    const flushFrame = () =>
      act(
        () =>
          new Promise<void>((resolve) => {
            requestAnimationFrame(() => resolve());
          }),
      );
    try {
      const firstMount = renderShell();
      await act(async () => {
        await Promise.resolve();
      });
      // Grow 1400 -> 2624 on wide HTML.
      fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
      await flushFrame();
      act(() => {
        setInnerWidth(2624);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("1096px");

      // Simulate same-origin reload while grown (sessionStorage retained, component state reset).
      firstMount.unmount();
      resetWidthStoreForTesting();
      renderShell();
      await act(async () => {
        await Promise.resolve();
      });

      // Narrow HTML (need 2008 < 2624) triggers a shrinking legacy fit -> keeps 480px rail (not 240px).
      fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
      await flushFrame();
      expect(fit).toHaveBeenLastCalledWith(2008);
      act(() => {
        setInnerWidth(2008);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("480px");

      // Collapsing right panel sends release and clears persisted growth so an un-grown reload at 2824 does not arm shrink targets.
      fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
      await flushFrame();
      expect(release).toHaveBeenCalledTimes(1);
      cleanup();
      resetWidthStoreForTesting();
      setInnerWidth(2824);
      writeSessionWorkspaceState("conv_ws", { open: true });
      renderShell();
      await act(async () => {
        await Promise.resolve();
      });
      fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
      await flushFrame();
      act(() => {
        setInnerWidth(2724);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("380px");
    } finally {
      w.omnigentDesktop = prevDesktop;
    }
  });

  it("preserves saved legacy base across a failed IPC read and clears it on explicit false or mid-shrink reload", async () => {
    setInnerWidth(2200);
    writePanelSizePreference("chatPreferredWidthPx", 1200);
    resetWidthStoreForTesting();
    let settingState: boolean | "fail" = true;
    const fit = vi.fn();
    const w = window as unknown as { omnigentDesktop?: Record<string, unknown> };
    const prevDesktop = w.omnigentDesktop;
    w.omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow: {
        getWidensWindow: async () => {
          if (settingState === "fail") throw new Error("ipc failed");
          return settingState;
        },
        setWidensWindow: async () => true,
        opened: vi.fn(),
        closed: vi.fn(),
        fit,
        release: vi.fn(),
      },
    };
    const flushFrame = () =>
      act(
        () =>
          new Promise<void>((resolve) => {
            requestAnimationFrame(() => resolve());
          }),
      );
    try {
      // Part 1: Failed IPC read (`null`) preserves saved growth; later successful reload shrinks cleanly.
      setInnerWidth(1400);
      const mount1 = renderShell();
      await act(async () => {
        await Promise.resolve();
      });
      fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
      await flushFrame();
      act(() => {
        setInnerWidth(2624);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("1096px");

      settingState = "fail";
      mount1.unmount();
      resetWidthStoreForTesting();
      const mount2 = renderShell();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      settingState = true;
      mount2.unmount();
      resetWidthStoreForTesting();
      const mount3 = renderShell();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
      await flushFrame();
      expect(fit).toHaveBeenLastCalledWith(2008);
      act(() => {
        setInnerWidth(2008);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("480px");
      fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
      await flushFrame();

      // Part 2: Grow 2200 -> 2624, dispatch shrink <= 2200, reload BEFORE resize completes -> must not restore stale base.
      mount3.unmount();
      resetWidthStoreForTesting();
      setInnerWidth(2200);
      writeSessionWorkspaceState("conv_ws", {
        open: true,
        rightRailTab: "subagents",
        selectedFilePath: null,
      });
      const mount4 = renderShell();
      await act(async () => {
        await Promise.resolve();
      });
      fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
      await flushFrame();
      act(() => {
        setInnerWidth(2624);
        window.dispatchEvent(new Event("resize"));
      });
      fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
      await flushFrame();
      expect(fit).toHaveBeenLastCalledWith(2008);
      mount4.unmount();
      resetWidthStoreForTesting();

      // Reload settled at 2200 on Agents tab, expand to 2824, open narrow HTML -> declined fit must NOT swallow shrink.
      setInnerWidth(2200);
      writeSessionWorkspaceState("conv_ws", {
        open: true,
        rightRailTab: "subagents",
        selectedFilePath: null,
      });
      const mount5 = renderShell();
      await act(async () => {
        await Promise.resolve();
      });
      act(() => {
        setInnerWidth(2824);
        window.dispatchEvent(new Event("resize"));
      });
      fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
      await flushFrame();
      expect(rail().style.width).toBe("480px");
      act(() => {
        setInnerWidth(2724);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("380px");

      // Part 3: Explicit `false` setting read clears saved growth so a later re-enabled mount does not arm shrink targets.
      fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
      await flushFrame();
      mount5.unmount();
      resetWidthStoreForTesting();
      setInnerWidth(1400);
      writeSessionWorkspaceState("conv_ws", {
        open: true,
        rightRailTab: "subagents",
        selectedFilePath: null,
      });
      const mount6 = renderShell();
      await act(async () => {
        await Promise.resolve();
      });
      fireEvent.click(screen.getByRole("button", { name: "Open HTML" }));
      await flushFrame();
      act(() => {
        setInnerWidth(2624);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("1096px");

      settingState = false;
      mount6.unmount();
      resetWidthStoreForTesting();
      const mount7 = renderShell();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      settingState = true;
      mount7.unmount();
      resetWidthStoreForTesting();
      setInnerWidth(2824);
      writeSessionWorkspaceState("conv_ws", {
        open: true,
        rightRailTab: "subagents",
        selectedFilePath: null,
      });
      renderShell();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      fireEvent.click(screen.getByRole("button", { name: "Open narrow HTML" }));
      await flushFrame();
      expect(rail().style.width).toBe("480px");
      act(() => {
        setInnerWidth(2724);
        window.dispatchEvent(new Event("resize"));
      });
      expect(rail().style.width).toBe("380px");
    } finally {
      w.omnigentDesktop = prevDesktop;
    }
  });
});
