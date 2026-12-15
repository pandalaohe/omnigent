import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { type ComponentProps, type ReactNode, useMemo } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useLocation } from "@/lib/routing";

const { copyTextMock } = vi.hoisted(() => ({ copyTextMock: vi.fn(() => Promise.resolve()) }));
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));
vi.mock("@/hooks/useSessionDocuments", () => ({ useSessionDocuments: vi.fn() }));

import { type SessionDocument, useSessionDocuments } from "@/hooks/useSessionDocuments";
import { useChatStore } from "@/store/chatStore";
import { FileViewerContext, type FileNavigationGuard } from "./FileViewerContext";
import { SessionDocuments } from "./SessionDocuments";

const useSessionDocumentsMock = vi.mocked(useSessionDocuments);
const refreshMock = vi.fn();
const refreshLatestMock = vi.fn();
const loadMoreMock = vi.fn();

const NOW = new Date(2026, 7, 20, 12, 0, 0);

function atLocal(year: number, monthIndex: number, day: number, hours = 0, minutes = 0): number {
  return Math.floor(new Date(year, monthIndex, day, hours, minutes).getTime() / 1000);
}

function makeDoc(overrides: Partial<SessionDocument> = {}): SessionDocument {
  return {
    sessionId: "conv_current",
    title: "Current session",
    path: "reports/plan.html",
    itemId: "item_1",
    createdAt: atLocal(2026, 7, 20, 9, 30),
    source: "open",
    ...overrides,
  };
}

function documentsResult(
  overrides: Partial<ReturnType<typeof useSessionDocuments>> = {},
): ReturnType<typeof useSessionDocuments> {
  return {
    documents: [],
    isLoading: false,
    isError: false,
    isTruncated: false,
    hasMore: false,
    isFetching: false,
    loadMore: loadMoreMock,
    refresh: refreshMock,
    refreshLatest: refreshLatestMock,
    ...overrides,
  };
}

function LocationProbe() {
  const location = useLocation();
  return (
    <div data-testid="location">
      {location.pathname}
      {location.search}
    </div>
  );
}

type DocumentsProps = ComponentProps<typeof SessionDocuments>;
type ViewerContext = NonNullable<ComponentProps<typeof FileViewerContext.Provider>["value"]>;
interface ViewerOptions {
  viewerOpen?: ViewerContext["openFile"];
  guardFileNavigation?: FileNavigationGuard;
}
const noOpenFile = () => undefined;

function TestFileViewer({
  openFile,
  guardFileNavigation,
  children,
}: {
  openFile: ViewerContext["openFile"];
  guardFileNavigation?: FileNavigationGuard;
  children: ReactNode;
}) {
  const value = useMemo<ViewerContext>(
    () => ({
      openFile,
      guardFileNavigation,
      openGithubTab: () => undefined,
      isChangedPath: () => false,
      conversationId: "conv_current",
      workspaceRoot: null,
      workspaceHome: null,
    }),
    [guardFileNavigation, openFile],
  );
  return <FileViewerContext.Provider value={value}>{children}</FileViewerContext.Provider>;
}

function documentsTree(props: Partial<DocumentsProps> = {}, options: ViewerOptions = {}) {
  const fullProps: DocumentsProps = {
    conversationId: "conv_current",
    currentSessionId: "conv_current",
    currentSessionTitle: "Current session",
    expanded: true,
    onToggleExpanded: vi.fn(),
    refreshToken: 0,
    ...props,
  };
  const content = (
    <MemoryRouter initialEntries={["/c/conv_current"]}>
      <SessionDocuments {...fullProps} />
      <LocationProbe />
    </MemoryRouter>
  );
  if (!options.viewerOpen && !options.guardFileNavigation) return content;
  return (
    <TestFileViewer
      openFile={options.viewerOpen ?? noOpenFile}
      guardFileNavigation={options.guardFileNavigation}
    >
      {content}
    </TestFileViewer>
  );
}

function renderDocuments(props: Partial<DocumentsProps> = {}, options: ViewerOptions = {}) {
  return render(documentsTree(props, options));
}

function visibleFileNames(): string[] {
  return screen
    .getAllByRole("button", { name: /^[\w.-]+\.(html|md|txt|json|png)$/ })
    .map((button) => button.textContent?.trim() ?? "");
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  useSessionDocumentsMock.mockReset();
  useSessionDocumentsMock.mockReturnValue(documentsResult());
  refreshMock.mockReset();
  refreshLatestMock.mockReset();
  loadMoreMock.mockReset();
  copyTextMock.mockClear();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("SessionDocuments states and refresh", () => {
  it("shows loading, explicit retry on error, and empty state", () => {
    useSessionDocumentsMock.mockReturnValue(documentsResult({ isLoading: true }));
    const loadingView = renderDocuments();
    expect(screen.getByText("Loading session documents…")).toBeInTheDocument();
    loadingView.unmount();

    useSessionDocumentsMock.mockReturnValue(documentsResult({ isError: true }));
    const errorView = renderDocuments();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refreshMock).toHaveBeenCalledTimes(1);
    errorView.unmount();

    useSessionDocumentsMock.mockReturnValue(documentsResult());
    renderDocuments();
    expect(screen.getByText("No session documents yet")).toBeInTheDocument();
  });

  it("refreshes when the panel refresh token changes and exposes the header count", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({ documents: [makeDoc(), makeDoc({ path: "reports/second.md" })] }),
    );
    const view = renderDocuments({ refreshToken: 0 });
    const header = screen.getByRole("button", { name: /Session documents/ });
    expect(header).toHaveAttribute("aria-expanded", "true");
    expect(header).toHaveTextContent("2");
    expect(refreshMock).not.toHaveBeenCalled();

    view.rerender(documentsTree({ refreshToken: 1 }));
    expect(refreshMock).toHaveBeenCalledTimes(1);
  });

  it("keeps load more available for an empty filter and clears filters visibly", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [makeDoc({ path: "reports/plan.html" })],
        hasMore: true,
      }),
    );
    renderDocuments();

    const search = screen.getByRole("searchbox", { name: "Session documents" });
    expect(search).toHaveAttribute("placeholder", "Search filename or session title");
    fireEvent.change(search, { target: { value: "nothing-matches" } });

    expect(screen.getByText("No documents match these filters")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(loadMoreMock).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(screen.getByRole("button", { name: "plan.html" })).toBeInTheDocument();
    expect(screen.getByRole("searchbox", { name: "Session documents" })).toHaveValue("");
  });

  it("shows load more even when the loaded list is empty", () => {
    useSessionDocumentsMock.mockReturnValue(documentsResult({ hasMore: true }));
    renderDocuments();
    expect(screen.getByText("No session documents yet")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(loadMoreMock).toHaveBeenCalledTimes(1);
  });

  it("keeps successful documents and load more visible when another history fails", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({ documents: [makeDoc()], hasMore: true, isError: true }),
    );
    renderDocuments();

    expect(screen.getByRole("button", { name: "plan.html" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(loadMoreMock).toHaveBeenCalledTimes(1);
  });

  it("explains truncated descendants while still offering to load older history", () => {
    useSessionDocumentsMock.mockReturnValue(documentsResult({ hasMore: true, isTruncated: true }));
    renderDocuments();

    expect(screen.getByText(/Some descendant sessions are outside this list/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(loadMoreMock).toHaveBeenCalledTimes(1);
  });

  it("checks the newest history on expansion and when the visible session becomes idle", () => {
    const { conversationId, sessionStatus } = useChatStore.getState();
    useChatStore.setState({ conversationId: "conv_current", sessionStatus: "idle" });
    try {
      const view = renderDocuments({ expanded: false });
      expect(refreshLatestMock).not.toHaveBeenCalled();

      view.rerender(documentsTree({ expanded: true }));
      expect(refreshLatestMock).toHaveBeenCalledTimes(1);
      act(() => useChatStore.setState({ sessionStatus: "running" }));
      expect(refreshLatestMock).toHaveBeenCalledTimes(1);
      act(() => useChatStore.setState({ sessionStatus: "idle" }));
      expect(refreshLatestMock).toHaveBeenCalledTimes(2);

      view.rerender(documentsTree({ visible: false }));
      act(() => useChatStore.setState({ sessionStatus: "running" }));
      act(() => useChatStore.setState({ sessionStatus: "idle" }));
      expect(refreshLatestMock).toHaveBeenCalledTimes(2);
      expect(refreshMock).not.toHaveBeenCalled();
    } finally {
      act(() => useChatStore.setState({ conversationId, sessionStatus }));
    }
  });
});

describe("SessionDocuments date and type filters", () => {
  const today = makeDoc({
    path: "reports/today.html",
    createdAt: atLocal(2026, 7, 20, 9),
  });
  const yesterday = makeDoc({
    path: "reports/yesterday.md",
    createdAt: atLocal(2026, 7, 19, 23, 59),
  });
  const weekStart = makeDoc({
    path: "reports/week-start.md",
    createdAt: atLocal(2026, 7, 14, 0, 0),
  });
  const tooOld = makeDoc({
    path: "reports/too-old.txt",
    createdAt: atLocal(2026, 7, 13, 23, 59),
  });

  it("defaults to today and uses inclusive browser-local day windows", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({ documents: [today, yesterday, weekStart, tooOld] }),
    );
    renderDocuments();

    expect(screen.getByRole("button", { name: "today.html" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "yesterday.md" })).toBeNull();
    expect(screen.queryByRole("button", { name: "week-start.md" })).toBeNull();

    const dates = screen.getByRole("group", { name: "Date range" });
    fireEvent.click(within(dates).getByRole("button", { name: "Yesterday" }));
    expect(screen.getByRole("button", { name: "yesterday.md" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "today.html" })).toBeNull();

    fireEvent.click(within(dates).getByRole("button", { name: "Last 7 days" }));
    expect(screen.getByRole("button", { name: "today.html" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "yesterday.md" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "week-start.md" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "too-old.txt" })).toBeNull();

    fireEvent.click(within(dates).getByRole("button", { name: "All" }));
    expect(screen.getByRole("button", { name: "too-old.txt" })).toBeInTheDocument();
  });

  it("supports a single custom day and an inclusive custom range from the calendar popover", () => {
    const day14 = makeDoc({
      path: "reports/day14.md",
      createdAt: atLocal(2026, 7, 14, 8),
    });
    const day16 = makeDoc({
      path: "reports/day16.md",
      createdAt: atLocal(2026, 7, 16, 8),
    });
    const day18 = makeDoc({
      path: "reports/day18.md",
      createdAt: atLocal(2026, 7, 18, 8),
    });
    const day19 = makeDoc({
      path: "reports/day19.md",
      createdAt: atLocal(2026, 7, 19, 8),
    });
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({ documents: [day14, day16, day18, day19] }),
    );
    renderDocuments();

    const calendar = screen.getByRole("button", { name: "Custom date range" });
    fireEvent.click(calendar);
    expect(screen.getByRole("button", { name: "2026-08-21" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Next month" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "2026-08-18" }));
    expect(calendar).toHaveTextContent("2026-08-18");
    expect(screen.getByRole("button", { name: "day18.md" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "day16.md" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "2026-08-16" }));
    expect(calendar).toHaveTextContent("2026-08-16 – 2026-08-18");
    expect(screen.getByRole("button", { name: "day16.md" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "day18.md" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "day19.md" })).toBeNull();
    expect(screen.queryByRole("button", { name: "day14.md" })).toBeNull();
  });

  it("updates the Today filter at browser-local midnight without reopening", () => {
    vi.useRealTimers();
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 7, 20, 23, 59));
    const tomorrow = makeDoc({
      path: "reports/next-day.md",
      createdAt: atLocal(2026, 7, 21, 0, 0),
    });
    useSessionDocumentsMock.mockReturnValue(documentsResult({ documents: [today, tomorrow] }));
    renderDocuments();
    expect(screen.getByRole("button", { name: "today.html" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "next-day.md" })).toBeNull();

    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(screen.queryByRole("button", { name: "today.html" })).toBeNull();
    expect(screen.getByRole("button", { name: "next-day.md" })).toBeInTheDocument();
  });

  it("shows present file-type chips, actual extensions, full-path titles, and filters by type", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [
          makeDoc({ path: "reports/page.html", itemId: "item_html" }),
          makeDoc({ path: "notes/summary.md", itemId: "item_md" }),
        ],
      }),
    );
    const { container } = renderDocuments();

    const types = screen.getByRole("group", { name: "File type" });
    expect(within(types).getByRole("button", { name: "All" })).toBeInTheDocument();
    expect(within(types).getByRole("button", { name: "Web" })).toBeInTheDocument();
    expect(within(types).getByRole("button", { name: "Docs" })).toBeInTheDocument();
    expect(within(types).queryByRole("button", { name: "Image" })).toBeNull();
    expect(within(types).queryByRole("button", { name: "Data" })).toBeNull();
    expect(within(types).queryByRole("button", { name: "Other" })).toBeNull();

    const pageButton = screen.getByRole("button", { name: "page.html" });
    expect(pageButton).toHaveAttribute("title", "reports/page.html");
    expect(pageButton.querySelector(".truncate")).not.toBeNull();
    expect(screen.getByText(".html")).toBeInTheDocument();
    expect(screen.getByText(".md")).toBeInTheDocument();

    fireEvent.click(within(types).getByRole("button", { name: "Docs" }));
    expect(screen.getByRole("button", { name: "summary.md" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "page.html" })).toBeNull();
    expect(container.querySelector("a[href]")).toBeNull();
  });
});

describe("SessionDocuments sort, grouping, and search", () => {
  it("sorts by newest default, oldest, and name", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [
          makeDoc({ path: "reports/alpha.md", createdAt: atLocal(2026, 7, 20, 8) }),
          makeDoc({ path: "reports/zebra.txt", createdAt: atLocal(2026, 7, 20, 9) }),
          makeDoc({ path: "reports/middle.html", createdAt: atLocal(2026, 7, 20, 10) }),
        ],
      }),
    );
    renderDocuments();

    expect(visibleFileNames()).toEqual(["middle.html", "zebra.txt", "alpha.md"]);

    const sort = screen.getByRole("combobox", { name: "Sort documents" });
    fireEvent.change(sort, { target: { value: "oldest" } });
    expect(visibleFileNames()).toEqual(["alpha.md", "zebra.txt", "middle.html"]);

    fireEvent.change(sort, { target: { value: "name" } });
    expect(visibleFileNames()).toEqual(["alpha.md", "middle.html", "zebra.txt"]);
  });

  it("groups by session with the current session first and collapsible child groups", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [
          makeDoc({
            sessionId: "conv_current",
            title: "Current session",
            path: "reports/current.md",
          }),
          makeDoc({
            sessionId: "conv_child",
            title: "Child session",
            path: "reports/child.html",
            itemId: "item_child",
          }),
        ],
      }),
    );
    renderDocuments();

    expect(visibleFileNames()).toEqual(["current.md", "child.html"]);
    const currentGroup = screen.getByRole("button", { name: /^Current session/ });
    const childGroup = screen.getByRole("button", { name: /^Child session/ });
    expect(
      currentGroup.compareDocumentPosition(childGroup) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(currentGroup).toHaveTextContent("1");
    expect(childGroup).toHaveTextContent("1");
    expect(childGroup).toHaveAttribute("aria-expanded", "true");

    fireEvent.click(childGroup);
    expect(childGroup).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("button", { name: "child.html" })).toBeNull();
    expect(screen.getByRole("button", { name: "current.md" })).toBeInTheDocument();

    fireEvent.click(childGroup);
    expect(childGroup).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: "child.html" })).toBeInTheDocument();
  });

  it("shows the session title on each row in flat mode", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [
          makeDoc({
            sessionId: "conv_current",
            title: "Current session",
            path: "reports/current.md",
          }),
          makeDoc({
            sessionId: "conv_child",
            title: "Child session",
            path: "reports/child.html",
          }),
        ],
      }),
    );
    renderDocuments();

    const groupToggle = screen.getByRole("button", { name: "Group by session" });
    expect(groupToggle).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(groupToggle);
    expect(groupToggle).toHaveAttribute("aria-pressed", "false");

    expect(screen.getByText("Current session")).toBeInTheDocument();
    expect(screen.getByText("Child session")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Current session/ })).toBeNull();
  });

  it("searches by filename or session title", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [
          makeDoc({
            sessionId: "conv_current",
            title: "Quarterly Review",
            path: "reports/plan.html",
          }),
          makeDoc({
            sessionId: "conv_child",
            title: "Child Notes",
            path: "notes/other.md",
          }),
        ],
      }),
    );
    renderDocuments();
    const search = screen.getByRole("searchbox", { name: "Session documents" });

    fireEvent.change(search, { target: { value: "quarterly" } });
    expect(screen.getByRole("button", { name: "plan.html" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "other.md" })).toBeNull();

    fireEvent.change(search, { target: { value: "other.md" } });
    expect(screen.getByRole("button", { name: "other.md" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "plan.html" })).toBeNull();
  });
});

describe("SessionDocuments dedup, writes, opening, copy, and source routes", () => {
  it("filters before dedup so the latest matching event wins and writes can be excluded", () => {
    const olderOpen = makeDoc({
      path: "reports/report.md",
      itemId: "item_open",
      createdAt: atLocal(2026, 7, 20, 9),
      source: "open",
    });
    const newerWrite = makeDoc({
      path: "reports/report.md",
      itemId: "item_write",
      createdAt: atLocal(2026, 7, 20, 10),
      source: "write",
    });
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({ documents: [olderOpen, newerWrite] }),
    );
    renderDocuments();

    const writes = screen.getByRole("button", { name: "Include writes" });
    const header = screen.getByRole("button", { name: /^Session documents/ });
    expect(within(header).getByText("1")).toBeInTheDocument();
    expect(screen.getByText("reports")).toBeInTheDocument();
    expect(screen.getByText("Written")).toBeInTheDocument();
    expect(writes).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: "Jump to source: report.md" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/archive/conv_current?item=item_write",
    );

    fireEvent.click(writes);
    expect(writes).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText("Requested")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Jump to source: report.md" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/archive/conv_current?item=item_open",
    );
  });

  it("keeps identical paths apart across sessions", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [
          makeDoc({
            sessionId: "conv_current",
            path: "reports/same.md",
            itemId: "item_current",
          }),
          makeDoc({
            sessionId: "conv_child",
            path: "reports/same.md",
            itemId: "item_child",
          }),
        ],
      }),
    );
    renderDocuments();
    expect(screen.getAllByRole("button", { name: "same.md" })).toHaveLength(2);
  });

  it("opens the current session document through the existing viewer with preview", () => {
    const viewerOpen = vi.fn();
    const onFileSelect = vi.fn();
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [makeDoc({ path: "reports/plan.html" })],
      }),
    );
    renderDocuments({ onFileSelect }, { viewerOpen });

    fireEvent.click(screen.getByRole("button", { name: "plan.html" }));
    expect(viewerOpen).toHaveBeenCalledWith("reports/plan.html", { preview: true });
    expect(onFileSelect).not.toHaveBeenCalled();
    expect(screen.getByTestId("location")).toHaveTextContent("/c/conv_current");
  });

  it("falls back to onFileSelect when no viewer context is mounted", () => {
    const onFileSelect = vi.fn();
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [makeDoc({ path: "reports/plan.html" })],
      }),
    );
    renderDocuments({ onFileSelect });

    fireEvent.click(screen.getByRole("button", { name: "plan.html" }));
    expect(onFileSelect).toHaveBeenCalledWith("reports/plan.html");
  });

  it("routes child-session documents with encoded session and path parameters", () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [
          makeDoc({
            sessionId: "conv/child",
            title: "Child session",
            path: "reports/a b.html",
            itemId: "item_child",
          }),
        ],
      }),
    );
    renderDocuments();

    fireEvent.click(screen.getByRole("button", { name: "a b.html" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/c/conv%2Fchild?file=reports%2Fa%20b.html&preview=1",
    );
  });

  it.each([
    ["plan.html", "/c/conv_child?file=reports%2Fplan.html&preview=1"],
    ["Jump to source: plan.html", "/archive/conv_child?item=item_1"],
  ])("defers %s to the existing file navigation guard", (name, target) => {
    const guardFileNavigation = vi.fn<FileNavigationGuard>();
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({ documents: [makeDoc({ sessionId: "conv_child" })] }),
    );
    renderDocuments({}, { guardFileNavigation });

    fireEvent.click(screen.getByRole("button", { name }));
    expect(guardFileNavigation).toHaveBeenCalledWith(null, undefined, expect.any(Function));
    expect(screen.getByTestId("location")).toHaveTextContent("/c/conv_current");

    guardFileNavigation.mockImplementation((_path, _options, commit) => commit());
    fireEvent.click(screen.getByRole("button", { name }));
    expect(screen.getByTestId("location")).toHaveTextContent(target);
  });

  it("copies the document path with feedback", async () => {
    useSessionDocumentsMock.mockReturnValue(
      documentsResult({
        documents: [makeDoc({ path: "reports/plan.html" })],
      }),
    );
    renderDocuments();

    const copy = screen.getByRole("button", { name: "Copy path: plan.html" });
    fireEvent.click(copy);
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith("reports/plan.html"));
    await waitFor(() => expect(copy.querySelector(".lucide-check")).not.toBeNull());
  });
});
