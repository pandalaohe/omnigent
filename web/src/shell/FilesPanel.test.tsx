import { useVirtualizer } from "@tanstack/react-virtual";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { type ComponentProps, useState } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { TooltipProvider } from "@/components/ui/tooltip";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type WorkspaceChangedFile,
  type WorkspaceFile,
  PathUnreachableError,
  RunnerOfflineError,
  fetchWorkspaceAllFiles,
  useWorkspaceAllFiles,
  useWorkspaceAsleep,
  useWorkspaceChangedFiles,
  useWorkspaceDirectories,
  useWorkspaceDirectory,
  useWorkspaceEnvironment,
  useWorkspaceFileSearch,
} from "@/hooks/useWorkspaceChangedFiles";
import type * as WorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type * as WorkspacePickerModule from "./WorkspacePicker";
import { FileViewerContext } from "./FileViewerContext";

const { copyTextMock } = vi.hoisted(() => ({ copyTextMock: vi.fn(() => Promise.resolve()) }));
vi.mock("@/hooks/useHostSshTarget", () => ({ useHostSshTarget: () => null }));
vi.mock("@/hooks/useServerFolders", async (importOriginal) => {
  const actual = await importOriginal<typeof ServerFoldersModule>();
  return {
    ...actual,
    useServerFolders: vi.fn(() => ({ data: [] })),
  };
});
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));

import { useSession } from "@/hooks/useSession";
import { useServerFolders } from "@/hooks/useServerFolders";
import type * as ServerFoldersModule from "@/hooks/useServerFolders";
import { type SessionDocument, useSessionDocuments } from "@/hooks/useSessionDocuments";
import { FilesPanel, fileListStatus, revealFolderInFilesPanel } from "./FilesPanel";
import { FilesPanelDrawer } from "./FilesPanelDrawer";
import { FolderTree } from "./FolderTree";
import { SCROLL_RESTORE_BUDGET_MS } from "./useScrollRestore";

vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  // Keep the module's PURE path helpers real. relativizeToWorkspace decides
  // the wire form (and therefore the authorization level) of every request the
  // panel makes, so stubbing it would test a fiction.
  ...(await importOriginal<typeof WorkspaceChangedFilesModule>()),
  useWorkspaceAllFiles: vi.fn(),
  useWorkspaceAsleep: vi.fn(),
  useWorkspaceChangedFiles: vi.fn(),
  useWorkspaceDirectory: vi.fn(),
  // The tree fetches expanded lazy dirs centrally via the plural hook; default
  // it to no expanded dirs (empty map). Tests that drive lazy content override.
  useWorkspaceDirectories: vi.fn(() => new Map()),
  useWorkspaceEnvironment: vi.fn(),
  useWorkspaceFileSearch: vi.fn(),
  // Typed paths list their parent directly, fresh, so the test controls the
  // one listing that decides between "file", "missing" and "incomplete".
  fetchWorkspaceAllFiles: vi.fn(),
  // Real exports consumed by `instanceof` checks (FlatFileList's offline
  // hint, FilesPanel's unreachable-location message); the full module mock
  // would otherwise drop them (undefined → instanceof throws).
  RunnerOfflineError: class extends Error {},
  PathUnreachableError: class extends Error {
    reachableRoots: string[];
    constructor(message?: string, reachableRoots: string[] = []) {
      super(message);
      this.reachableRoots = reachableRoots;
    }
  },
}));

// Stub only the browser component -- its own suite covers its behaviour, and
// driving its host-filesystem fetches here would test the wrong thing. The
// real path helpers stay, since other code under test imports them.
vi.mock("./WorkspacePicker", async (importOriginal) => ({
  ...(await importOriginal<typeof WorkspacePickerModule>()),
  HostWorkspacePicker: ({ onSelect }: { onSelect?: (p: string) => void }) => (
    <>
      <button type="button" data-testid="stub-picker-navigate">
        browse /etc
      </button>
      <button type="button" data-testid="stub-picker-confirm" onClick={() => onSelect?.("/etc")}>
        confirm /etc
      </button>
    </>
  ),
}));

// The panel reads the session's host to point the directory browser at it.
let sandboxStarting = false;
vi.mock("@/hooks/useSessionReconnect", () => ({
  useSandboxStarting: () => sandboxStarting,
}));
vi.mock("@/hooks/useSession", () => ({
  useSession: vi.fn(() => ({ session: { hostId: "host_test" } })),
}));
vi.mock("@/hooks/useSessionDocuments", () => ({
  useSessionDocuments: vi.fn(),
}));

const useAllFilesMock = vi.mocked(useWorkspaceAllFiles);
const useAsleepMock = vi.mocked(useWorkspaceAsleep);
const useChangedFilesMock = vi.mocked(useWorkspaceChangedFiles);
const useDirectoryMock = vi.mocked(useWorkspaceDirectory);
const useDirectoriesMock = vi.mocked(useWorkspaceDirectories);
const useEnvironmentMock = vi.mocked(useWorkspaceEnvironment);
const useSearchMock = vi.mocked(useWorkspaceFileSearch);
const useSessionDocumentsMock = vi.mocked(useSessionDocuments);
const fetchAllFilesMock = vi.mocked(fetchWorkspaceAllFiles);
const allFilesRefetchMock = vi.fn(() => Promise.resolve());
const changedFilesRefetchMock = vi.fn(() => Promise.resolve());
const searchRefetchMock = vi.fn(() => Promise.resolve());
// Stable FileViewer context for the typed-path flow: a module-scope value
// keeps the context-value lint rule quiet across renders.
const typedOpenFileMock = vi.fn();
const TYPED_VIEWER = {
  openFile: typedOpenFileMock,
  openGithubTab: () => undefined,
  isChangedPath: () => false,
  conversationId: undefined as string | undefined,
  workspaceRoot: "/opt/work/proj",
  workspaceHome: "/opt/work",
};

function file(path: string, bytes = 10): WorkspaceFile {
  return {
    bytes,
    modified_at: null,
    name: path.split("/").at(-1) ?? path,
    path,
    type: "file",
  };
}

function dir(path: string): WorkspaceFile {
  return {
    bytes: null,
    modified_at: null,
    name: path.split("/").at(-1) ?? path,
    path,
    type: "directory",
  };
}

function changedFile(
  path: string,
  status: WorkspaceChangedFile["status"] = "modified",
  linesAdded: number | null = null,
  linesRemoved: number | null = null,
): WorkspaceChangedFile {
  return {
    bytes: 10,
    modified_at: null,
    name: path.split("/").at(-1) ?? path,
    path,
    status,
    lines_added: linesAdded,
    lines_removed: linesRemoved,
  };
}

function allFilesResult(files: WorkspaceFile[]) {
  return {
    data: { available: true, data: files },
    error: null,
    isError: false,
    isLoading: false,
    refetch: allFilesRefetchMock,
  } as unknown as ReturnType<typeof useWorkspaceAllFiles>;
}

function changedFilesResult(files: WorkspaceChangedFile[] = []) {
  return {
    data: { available: true, data: files },
    error: null,
    isError: false,
    isLoading: false,
    refetch: changedFilesRefetchMock,
  } as unknown as ReturnType<typeof useWorkspaceChangedFiles>;
}

function unloadedResult() {
  return { data: undefined, error: null, isError: false, isLoading: false } as unknown;
}

function directoryResult(files: WorkspaceFile[] = []) {
  return {
    data: files,
    error: null,
    isError: false,
    isLoading: false,
  } as unknown as ReturnType<typeof useWorkspaceDirectory>;
}

function environmentResult(
  root: string | null = null,
  reachable: {
    unconfined: boolean;
    roots: { path: string; access: string; origin: string }[];
  } | null = null,
) {
  return {
    data: { available: true, root, home: "/opt/work", reachable },
    isLoading: false,
    isError: false,
    error: null,
  } as unknown as ReturnType<typeof useWorkspaceEnvironment>;
}

function searchResult(
  files: WorkspaceFile[] | undefined = undefined,
  isFetching = false,
  isPlaceholderData = false,
  truncated = false,
) {
  return {
    data: files === undefined ? undefined : { files, truncated },
    isFetching,
    isPlaceholderData,
    isLoading: false,
    isError: false,
    error: null,
    refetch: searchRefetchMock,
  } as unknown as ReturnType<typeof useWorkspaceFileSearch>;
}

function renderPanel({
  conversationId,
  flatView = false,
  showHidden = false,
  files,
  changedFiles = [],
  onClose,
  workingDir = null,
  treeSearchResults = [],
  isSearching = false,
  isSearchPlaceholder = false,
  isSearchTruncated = false,
  visible,
  reachable = null,
  onFileSelect = vi.fn(),
  listsLoaded = true,
  environment,
}: {
  conversationId: string;
  flatView?: boolean;
  showHidden?: boolean;
  files: WorkspaceFile[];
  changedFiles?: WorkspaceChangedFile[];
  onClose?: () => void;
  workingDir?: string | null;
  treeSearchResults?: WorkspaceFile[] | undefined;
  isSearching?: boolean;
  isSearchPlaceholder?: boolean;
  isSearchTruncated?: boolean;
  visible?: boolean;
  reachable?: {
    unconfined: boolean;
    roots: { path: string; access: string; origin: string }[];
  } | null;
  onFileSelect?: (path: string) => void;
  /** False: both list queries are disabled and hold no data (nothing could serve them). */
  listsLoaded?: boolean;
  /** The environment query's state; defaults to a loaded environment. */
  environment?: { data: unknown; isLoading: boolean; isError: boolean; error: Error | null };
}) {
  useAllFilesMock.mockReturnValue(
    listsLoaded
      ? allFilesResult(files)
      : (unloadedResult() as ReturnType<typeof useWorkspaceAllFiles>),
  );
  useChangedFilesMock.mockReturnValue(
    listsLoaded
      ? changedFilesResult(changedFiles)
      : (unloadedResult() as ReturnType<typeof useWorkspaceChangedFiles>),
  );
  useDirectoryMock.mockReturnValue(directoryResult());
  useEnvironmentMock.mockReturnValue(
    (environment as ReturnType<typeof useWorkspaceEnvironment> | undefined) ??
      environmentResult(workingDir, reachable),
  );
  useSearchMock.mockReturnValue(
    searchResult(treeSearchResults, isSearching, isSearchPlaceholder, isSearchTruncated),
  );

  return render(panelAt(conversationId, { flatView, onFileSelect, showHidden, onClose, visible }));
}

/** A fresh routed FilesPanel element, so rerenders re-read the hook mocks. */
function panelAt(conversationId: string, props: Partial<ComponentProps<typeof FilesPanel>> = {}) {
  return (
    <MemoryRouter initialEntries={[`/c/${conversationId}`]}>
      <Routes>
        <Route
          path="/c/:conversationId"
          element={
            <FilesPanel
              sort="recent"
              onSortChange={vi.fn()}
              flatView={false}
              onFileSelect={vi.fn()}
              showHidden={false}
              onShowHiddenChange={vi.fn()}
              {...props}
            />
          }
        />
      </Routes>
    </MemoryRouter>
  );
}

function emptyDocumentsResult(): ReturnType<typeof useSessionDocuments> {
  return {
    documents: [],
    isLoading: false,
    isError: false,
    isTruncated: false,
    hasMore: false,
    isFetching: false,
    loadMore: vi.fn(),
    refresh: vi.fn(),
    refreshLatest: vi.fn(),
  };
}

beforeEach(() => {
  useAllFilesMock.mockReset();
  useAsleepMock.mockReturnValue(false);
  useSessionDocumentsMock.mockReset();
  useSessionDocumentsMock.mockReturnValue(emptyDocumentsResult());
  useChangedFilesMock.mockReset();
  useDirectoryMock.mockReset();
  useDirectoriesMock.mockClear();
  useEnvironmentMock.mockReset();
  useSearchMock.mockReset();
  fetchAllFilesMock.mockReset();
  allFilesRefetchMock.mockClear();
  changedFilesRefetchMock.mockClear();
  searchRefetchMock.mockClear();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("FilesPanel working folder directory", () => {
  it("shows the full path with the former heading typography", () => {
    renderPanel({
      conversationId: "conv_wdir_posix",
      files: [],
      workingDir: "/opt/work/my-project",
    });
    const field = screen.getByTestId("browse-location-path");
    expect(field).toHaveTextContent("/opt/work/my-project");
    expect(field.querySelector("bdi")?.parentElement).toHaveClass("font-medium", "text-ui");
    expect(field.querySelector("bdi")?.parentElement).not.toHaveClass("font-mono");
    expect(screen.queryByRole("button", { name: "Back to working folder" })).toBeNull();
  });

  it("shows the full path in the location field", () => {
    renderPanel({
      conversationId: "conv_wdir_title",
      files: [],
      workingDir: "/opt/work/my-project",
    });
    const field = screen.getByTestId("browse-location-path");
    expect(field).toHaveTextContent("/opt/work/my-project");
  });

  it("handles Windows-style paths correctly", () => {
    renderPanel({
      conversationId: "conv_wdir_win",
      files: [],
      workingDir: "C:\\work\\foo\\my-project",
    });
    expect(screen.getByTestId("browse-location-path")).toHaveTextContent(
      "C:\\work\\foo\\my-project",
    );
  });

  it("does not render a directory label when workingDir is null", () => {
    renderPanel({ conversationId: "conv_wdir_null", files: [] });
    expect(screen.queryByText("Working folder")).toBeNull();
    // There should be no element with a title that looks like a path
    expect(screen.queryByTitle("/")).toBeNull();
  });
});

describe("FilesPanel header role", () => {
  it("omits the redundant Working folder heading in the standalone card", () => {
    renderPanel({ conversationId: "conv_header_card", files: [] });
    expect(screen.queryByText("Working folder")).toBeNull();
    // Content is always shown — the tree search box is part of it.
    const search = screen.getByRole("searchbox", { name: "Search all files" });
    expect(search).toBeInTheDocument();
    expect(search).toHaveAttribute("placeholder", "Find files by name");
    expect(screen.queryByRole("group", { name: "Search mode" })).not.toBeInTheDocument();
    expect(search.parentElement).toHaveClass("rounded-lg");
    expect(search.parentElement).not.toHaveClass("rounded-full");
  });

  it("labels the changed-files scope with a Changes heading", () => {
    renderPanel({
      conversationId: "conv_header_changes",
      files: [],
      flatView: true,
      workingDir: "/opt/work/proj",
    });
    const changesHeading = screen.getByRole("heading", { name: "Changes" });
    expect(changesHeading).toBeInTheDocument();
    expect(changesHeading).toHaveClass("pl-1");
    expect(changesHeading.parentElement).toHaveClass("h-11");
    expect(screen.queryByRole("heading", { name: "Working folder" })).toBeNull();
    expect(screen.queryByTestId("browse-location-path")).toBeNull();
    expect(screen.queryByRole("button", { name: "Go to parent folder" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Copy folder path: proj" })).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh files" })).toBeInTheDocument();
    expect(screen.getByRole("searchbox", { name: "Search changed files" })).toBeInTheDocument();
  });

  it("uses the breadcrumb as the frameless inline-rail header", () => {
    useAllFilesMock.mockReturnValue(allFilesResult([]));
    useChangedFilesMock.mockReturnValue(changedFilesResult([]));
    useDirectoryMock.mockReturnValue(directoryResult());
    useEnvironmentMock.mockReturnValue(environmentResult("/opt/work/workspace"));
    useSearchMock.mockReturnValue(searchResult());

    render(
      <MemoryRouter initialEntries={["/c/conv_header_frameless"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                frameless
                flatView={false}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.queryByText("Working folder")).toBeNull();
    const field = screen.getByTestId("browse-location-path");
    expect(field).toHaveTextContent("/opt/work/workspace");
    expect(field.querySelector("bdi")?.parentElement).toHaveClass("font-medium", "text-ui");
    expect(screen.getByRole("searchbox", { name: "Search all files" })).toBeInTheDocument();
  });

  it("keeps the Close button in the drawer without a redundant heading", () => {
    renderPanel({ conversationId: "conv_header_drawer", files: [], onClose: vi.fn() });
    expect(screen.queryByText("Working folder")).toBeNull();
    expect(screen.getByRole("button", { name: "Close files" })).toBeInTheDocument();
  });
});

describe("FilesPanel hidden-files toggle icon", () => {
  // The icon previews the action the toggle will perform.
  it("shows a slashed eye when clicking will hide hidden files", () => {
    renderPanel({ conversationId: "conv_eye_on", files: [], showHidden: true });
    const toggle = screen.getByRole("button", { name: "Hide hidden files" });
    expect(toggle).toHaveAttribute("data-size", "icon-sm");
    expect(toggle.querySelector(".lucide-eye-off")).not.toBeNull();
  });

  it("shows a plain eye when clicking will reveal hidden files", () => {
    renderPanel({ conversationId: "conv_eye_off", files: [], showHidden: false });
    const toggle = screen.getByRole("button", { name: "Show hidden files" });
    expect(toggle.querySelector(".lucide-eye")).not.toBeNull();
    expect(toggle.querySelector(".lucide-eye-off")).toBeNull();
  });
});

describe("FilesPanel before the workspace environment answers", () => {
  const environment = (state: { isLoading?: boolean; error?: Error }) => ({
    data: undefined,
    isLoading: state.isLoading ?? false,
    isError: state.error !== undefined,
    error: state.error ?? null,
  });

  it.each([false, true])(
    "says it's loading, not that the list is empty (flatView=%s)",
    (flatView) => {
      renderPanel({
        conversationId: "conv_env_pending",
        flatView,
        files: [],
        listsLoaded: false,
        environment: environment({ isLoading: true }),
      });

      expect(screen.getByText("Loading…")).toBeInTheDocument();
      expect(screen.queryByText("No files in workspace")).not.toBeInTheDocument();
      expect(screen.queryByText("No workspace changes yet")).not.toBeInTheDocument();
    },
  );

  it.each([false, true])("shows why the environment failed (flatView=%s)", (flatView) => {
    renderPanel({
      conversationId: "conv_env_failed",
      flatView,
      files: [],
      listsLoaded: false,
      environment: environment({ error: new Error("environment unavailable") }),
    });

    expect(screen.getByText("Failed to load: environment unavailable")).toBeInTheDocument();
  });

  it.each([
    [
      "the environment has loaded",
      { data: undefined, isLoading: true, isError: false, error: null },
      { data: {}, isLoading: false, isError: true, error: new Error("refetch failed") },
    ],
    [
      "the list has data",
      { data: { data: [] }, isLoading: false, isError: false, error: null },
      { data: undefined, isLoading: false, isError: true, error: new Error("unavailable") },
    ],
  ])("keeps a list's own state once %s", (_case, list, environmentStatus) => {
    expect(fileListStatus(list, environmentStatus)).toEqual({
      isLoading: list.isLoading,
      isError: false,
      error: null,
    });
  });
});

describe("FilesPanel on an asleep sandbox", () => {
  it.each([true, false])(
    "says the sandbox is offline instead of an empty workspace (flatView=%s)",
    (flatView) => {
      useAsleepMock.mockReturnValue(true);
      renderPanel({ conversationId: "conv_asleep", flatView, files: [], listsLoaded: false });

      expect(screen.getByText("Sandbox is offline")).toBeInTheDocument();
      expect(screen.queryByText("No files in workspace")).not.toBeInTheDocument();
      expect(screen.queryByText("No workspace changes yet")).not.toBeInTheDocument();
    },
  );

  it("says the sandbox is starting while Reconnect host wakes it", () => {
    useAsleepMock.mockReturnValue(true);
    sandboxStarting = true;
    try {
      renderPanel({ conversationId: "conv_asleep", files: [], listsLoaded: false });
      expect(screen.getByRole("status")).toHaveTextContent("Starting sandbox…");
      expect(screen.queryByText("Send a message in the chat to start it again.")).toBeNull();
    } finally {
      sandboxStarting = false;
    }
  });

  it("keeps showing a list cached before the sandbox went offline", () => {
    useAsleepMock.mockReturnValue(true);
    renderPanel({ conversationId: "conv_asleep", files: [file("README.md")] });

    expect(screen.getByText("README.md")).toBeInTheDocument();
    expect(screen.queryByText("Sandbox is offline")).not.toBeInTheDocument();
  });
});

describe("FilesPanel while its sandbox launches", () => {
  afterEach(() => {
    sandboxStarting = false;
  });

  it.each([true, false])(
    "says the sandbox is starting instead of the failed environment read (flatView=%s)",
    (flatView) => {
      sandboxStarting = true;
      renderPanel({
        conversationId: "conv_launching",
        flatView,
        files: [],
        listsLoaded: false,
        environment: { data: undefined, isLoading: false, isError: true, error: new Error("409 ") },
      });

      expect(screen.getByRole("status")).toHaveTextContent("Starting sandbox…");
      expect(screen.queryByText(/Failed to load/)).not.toBeInTheDocument();
    },
  );

  it("keeps showing a list that loaded while the sandbox starts", () => {
    sandboxStarting = true;
    renderPanel({ conversationId: "conv_launching", files: [file("README.md")] });

    expect(screen.getByText("README.md")).toBeInTheDocument();
    expect(screen.queryByText("Starting sandbox…")).not.toBeInTheDocument();
  });
});

describe("FilesPanel scope (fixed by the caller's Files/Changes tab)", () => {
  it("does not enable the root filesystem listing while showing Changed files", () => {
    renderPanel({
      conversationId: "conv_changed_only",
      flatView: true,
      files: [file("src/App.tsx")],
      changedFiles: [changedFile("src/App.tsx")],
    });

    expect(useChangedFilesMock).toHaveBeenCalledWith("conv_changed_only", {
      enabled: true,
    });
    expect(useAllFilesMock).toHaveBeenCalledWith("conv_changed_only", { enabled: false }, "");
    expect(useSearchMock).toHaveBeenCalledWith(
      "conv_changed_only",
      "",
      "",
      "",
      { enabled: false },
      "",
    );
  });

  it("enables the root filesystem listing while showing All files", () => {
    renderPanel({
      conversationId: "conv_all_files",
      flatView: false,
      files: [file("src/App.tsx")],
      changedFiles: [changedFile("src/App.tsx")],
    });

    expect(useAllFilesMock).toHaveBeenCalledWith("conv_all_files", { enabled: true }, "");
    expect(useSearchMock).toHaveBeenCalledWith(
      "conv_all_files",
      "",
      "",
      "",
      { enabled: false },
      "",
    );
  });

  it("does not render an in-panel scope switch (scope is the rail tab now)", () => {
    // The Changed|All segmented control was replaced by two peer rail tabs;
    // the panel itself no longer offers a scope toggle.
    renderPanel({
      conversationId: "conv_no_switch",
      flatView: false,
      files: [file("src/App.tsx")],
    });

    expect(screen.queryByRole("radiogroup", { name: "File scope" })).toBeNull();
    expect(screen.queryByRole("radio", { name: /^changed$/i })).toBeNull();
    expect(screen.queryByRole("radio", { name: /^all$/i })).toBeNull();
  });
});

describe("FilesPanel changed files search", () => {
  it("shows the search field only for the Changed view", () => {
    const files = [file("src/App.tsx")];

    const { rerender } = renderPanel({ conversationId: "conv_search_visible", files });

    expect(screen.queryByRole("searchbox", { name: "Search changed files" })).toBeNull();

    rerender(
      <MemoryRouter initialEntries={["/c/conv_search_visible"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={true}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByRole("searchbox", { name: "Search changed files" })).toBeInTheDocument();
  });

  it("filters already-loaded changed files case-insensitively", () => {
    renderPanel({
      conversationId: "conv_search_filter",
      flatView: true,
      files: [file("src/components/Button.tsx"), file("docs/Guide.md")],
      changedFiles: [changedFile("src/components/Button.tsx"), changedFile("docs/Guide.md")],
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search changed files" }), {
      target: { value: "BUTTON" },
    });

    expect(screen.getByText((text) => text.includes("Button.tsx"))).toBeInTheDocument();
    expect(screen.queryByText("Guide.md")).toBeNull();

    fireEvent.change(screen.getByRole("searchbox", { name: "Search changed files" }), {
      target: { value: "" },
    });

    expect(screen.getByText((text) => text.includes("Button.tsx"))).toBeInTheDocument();
    expect(screen.getByText("Guide.md")).toBeInTheDocument();
  });

  it("clears the search query when switching from Changed to Explore view", () => {
    const { rerender } = renderPanel({
      conversationId: "conv_search_clear",
      flatView: true,
      files: [file("src/App.tsx")],
      changedFiles: [changedFile("src/App.tsx")],
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search changed files" }), {
      target: { value: "App" },
    });
    // Confirm the query is active before switching tabs
    expect(screen.getByRole("searchbox", { name: "Search changed files" })).toHaveValue("App");

    // Switch to Explore (tree) view
    rerender(
      <MemoryRouter initialEntries={["/c/conv_search_clear"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={false}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    // Switch back to Changed view
    rerender(
      <MemoryRouter initialEntries={["/c/conv_search_clear"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={true}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    // useEffect resets changedSearch when flatView becomes false, so the box should be empty on return
    expect(screen.getByRole("searchbox", { name: "Search changed files" })).toHaveValue("");
  });

  it("matches changed files by full path, not just filename", () => {
    renderPanel({
      conversationId: "conv_search_path",
      flatView: true,
      files: [file("src/components/Button.tsx"), file("docs/Guide.md")],
      changedFiles: [changedFile("src/components/Button.tsx"), changedFile("docs/Guide.md")],
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search changed files" }), {
      target: { value: "src/components" },
    });

    // Directory prefix "src/components" matches src/components/Button.tsx via f.path
    expect(screen.getByText((text) => text.includes("Button.tsx"))).toBeInTheDocument();
    // docs/Guide.md does not share the path prefix
    expect(screen.queryByText("docs/Guide.md")).toBeNull();
  });

  it("renders a Close button in full-screen drawer mode", () => {
    // Passing `onClose` switches the panel into its full-screen layout
    // — the drawer's chrome.
    const onClose = vi.fn();
    renderPanel({
      conversationId: "conv_fullscreen",
      files: [file("src/App.tsx")],
      onClose,
    });

    const closeButton = screen.getByRole("button", { name: "Close files" });
    expect(closeButton).toBeInTheDocument();

    fireEvent.click(closeButton);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("preserves inline folder expansion state when opening the drawer", () => {
    vi.useFakeTimers();
    const files = [file("docs/Guide.md"), file("src/App.tsx")];
    useAllFilesMock.mockReturnValue(allFilesResult(files));
    useChangedFilesMock.mockReturnValue(changedFilesResult());
    useDirectoryMock.mockReturnValue(directoryResult());
    useEnvironmentMock.mockReturnValue(environmentResult());
    useSearchMock.mockReturnValue(searchResult());

    function Harness() {
      const [drawerOpen, setDrawerOpen] = useState(false);
      const [showHidden, setShowHidden] = useState(false);
      return (
        <MemoryRouter initialEntries={["/c/conv_drawer_preserves_tree"]}>
          <Routes>
            <Route
              path="/c/:conversationId"
              element={
                <>
                  <FilesPanelDrawer
                    sort="recent"
                    onSortChange={vi.fn()}
                    open={drawerOpen}
                    onClose={() => setDrawerOpen(false)}
                    onFileSelect={vi.fn()}
                    flatView={false}
                    showHidden={showHidden}
                    onShowHiddenChange={setShowHidden}
                  />
                  {!drawerOpen && (
                    <>
                      <button type="button" onClick={() => setDrawerOpen(true)}>
                        open drawer
                      </button>
                      <FilesPanel
                        sort="recent"
                        onSortChange={vi.fn()}
                        flatView={false}
                        onFileSelect={vi.fn()}
                        showHidden={showHidden}
                        onShowHiddenChange={setShowHidden}
                      />
                    </>
                  )}
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      );
    }

    render(<Harness />);

    const drawer = screen.getByTestId("files-panel-drawer");
    expect(drawer).toHaveClass("shadow-none");
    expect(drawer).not.toHaveClass("shadow-lg");

    const srcFolder = screen.getByRole("button", { name: /src\//i });
    expect(srcFolder).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("App.tsx")).toBeInTheDocument();

    fireEvent.click(srcFolder);
    expect(srcFolder).toHaveAttribute("aria-expanded", "false");
    act(() => vi.advanceTimersByTime(180));
    expect(screen.queryByText("App.tsx")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "open drawer" }));

    expect(drawer).toHaveClass("shadow-lg");
    expect(drawer).not.toHaveClass("shadow-none");
    const drawerSrcFolder = screen.getByRole("button", { name: /src\//i });
    expect(drawerSrcFolder).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("App.tsx")).toBeNull();
  });

  it("preserves eye-icon (show-hidden) state when opening the drawer", () => {
    useAllFilesMock.mockReturnValue(allFilesResult([file("src/App.tsx")]));
    useChangedFilesMock.mockReturnValue(changedFilesResult());
    useDirectoryMock.mockReturnValue(directoryResult());
    useEnvironmentMock.mockReturnValue(environmentResult());
    useSearchMock.mockReturnValue(searchResult());

    function Harness() {
      const [drawerOpen, setDrawerOpen] = useState(false);
      const [showHidden, setShowHidden] = useState(false);
      return (
        <MemoryRouter initialEntries={["/c/conv_drawer_preserves_eye"]}>
          <Routes>
            <Route
              path="/c/:conversationId"
              element={
                <>
                  <FilesPanelDrawer
                    sort="recent"
                    onSortChange={vi.fn()}
                    open={drawerOpen}
                    onClose={() => setDrawerOpen(false)}
                    onFileSelect={vi.fn()}
                    flatView={false}
                    showHidden={showHidden}
                    onShowHiddenChange={setShowHidden}
                  />
                  {!drawerOpen && (
                    <>
                      <button type="button" onClick={() => setDrawerOpen(true)}>
                        open drawer
                      </button>
                      <FilesPanel
                        sort="recent"
                        onSortChange={vi.fn()}
                        flatView={false}
                        onFileSelect={vi.fn()}
                        showHidden={showHidden}
                        onShowHiddenChange={setShowHidden}
                      />
                    </>
                  )}
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      );
    }

    render(<Harness />);

    // Toggle "show hidden" on in the inline panel
    expect(screen.getByRole("button", { name: "Show hidden files" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show hidden files" }));

    // Open the drawer
    fireEvent.click(screen.getByRole("button", { name: "open drawer" }));

    // Drawer should reflect the same show-hidden state (toggle now reads "Hide hidden files")
    expect(screen.getByRole("button", { name: "Hide hidden files" })).toBeInTheDocument();
  });

  it("keeps hidden search results hidden until the hidden-file toggle is enabled", () => {
    useAllFilesMock.mockReturnValue(allFilesResult([file(".env"), file("src/App.tsx")]));
    useChangedFilesMock.mockReturnValue(
      changedFilesResult([changedFile(".env"), changedFile("src/App.tsx")]),
    );
    useDirectoryMock.mockReturnValue(directoryResult());
    useEnvironmentMock.mockReturnValue(environmentResult());
    useSearchMock.mockReturnValue(searchResult());

    function Harness() {
      const [showHidden, setShowHidden] = useState(false);
      return (
        <MemoryRouter initialEntries={["/c/conv_search_hidden"]}>
          <Routes>
            <Route
              path="/c/:conversationId"
              element={
                <FilesPanel
                  sort="recent"
                  onSortChange={vi.fn()}
                  flatView={true}
                  onFileSelect={vi.fn()}
                  showHidden={showHidden}
                  onShowHiddenChange={setShowHidden}
                />
              }
            />
          </Routes>
        </MemoryRouter>
      );
    }
    render(<Harness />);

    fireEvent.change(screen.getByRole("searchbox", { name: "Search changed files" }), {
      target: { value: ".env" },
    });

    expect(screen.queryByText(".env")).toBeNull();
    expect(screen.getByText('No changed files match ".env"')).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Show hidden files" }));

    expect(screen.getByText(".env")).toBeInTheDocument();
  });
});

describe("FilesPanel tree (Explore) search", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows the search box for the Explore view but not the Changed view", () => {
    // Tree view (flatView=false) should have the tree search box
    const { rerender } = renderPanel({
      conversationId: "conv_tree_search_visible",
      files: [file("src/App.tsx")],
    });

    expect(screen.getByRole("searchbox", { name: "Search all files" })).toBeInTheDocument();
    // The changed-files search must not appear in tree mode
    expect(screen.queryByRole("searchbox", { name: "Search changed files" })).toBeNull();

    // Switch to Changed view
    rerender(
      <MemoryRouter initialEntries={["/c/conv_tree_search_visible"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={true}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    // Changed view has its own search box; tree search must not be present
    expect(screen.getByRole("searchbox", { name: "Search changed files" })).toBeInTheDocument();
    expect(screen.queryByRole("searchbox", { name: "Search all files" })).toBeNull();
  });

  it("shows search results as a flat list after the debounce fires", () => {
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_search_results",
      files: [file("src/App.tsx")],
      treeSearchResults: [file("abc/test.md"), file("src/main.py")],
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "test" },
    });

    // Before the debounce fires the tree is still shown, not search results
    expect(screen.queryByText("abc/test.md")).toBeNull();

    // Advance past the 300 ms debounce
    act(() => {
      vi.advanceTimersByTime(300);
    });

    // Both search result paths must be visible; the tree's top-level node
    // ("src") would still be in the DOM as a folder button so we only assert
    // on the flat result paths that prove search mode is active
    expect(screen.getByText((t) => t.includes("abc/test.md"))).toBeInTheDocument();
    expect(screen.getByText((t) => t.includes("src/main.py"))).toBeInTheDocument();
  });

  it("tells the user when the server stopped searching early instead of a flat no-match", () => {
    // The hook now carries the server's truncated flag; the panel must hand it
    // to the tree so an empty result on a huge repo is not shown as definitive.
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_search_truncated",
      files: [file("src/App.tsx")],
      treeSearchResults: [],
      isSearchTruncated: true,
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "reyden" },
    });
    act(() => {
      vi.advanceTimersByTime(300);
    });

    expect(screen.getByText(/No files match "reyden"/)).toHaveTextContent(
      "the search stopped early, so results may be incomplete",
    );
  });

  it("does not render stale results from a previous query while the new one loads", () => {
    // React Query keeps the prior term's results (placeholderData) in `data`
    // while the new term is fetching. Those must NOT render as if they matched
    // the new query — a slow runner would otherwise show a previous search's
    // answers. FilesPanel drops placeholder data, so the tree shows "Searching…".
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_search_stale",
      files: [file("src/App.tsx")],
      // These are the PREVIOUS query's results, still in `data` as placeholder.
      treeSearchResults: [file("stale/prev.md")],
      isSearching: true,
      isSearchPlaceholder: true,
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "fresh" },
    });
    act(() => {
      vi.advanceTimersByTime(300);
    });

    // The stale result must not appear; the loading state shows instead.
    expect(screen.queryByText((t) => t.includes("stale/prev.md"))).toBeNull();
    expect(screen.getByText("Searching…")).toBeInTheDocument();
  });

  it("drops back to the tree synchronously when a folder result is revealed", () => {
    // Revealing a folder from search must clear the DEBOUNCED query too, not
    // just the raw input — FolderTree renders search mode off the debounced
    // value, so clearing only the raw query would leave the flat results up for
    // the 300ms window and the reveal scroll would target unmounted rows. We
    // assert the results list is gone WITHOUT advancing timers.
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_reveal_exits_search",
      files: [file("src/App.tsx"), dir("src")],
      treeSearchResults: [dir("src")],
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "src" },
    });
    act(() => {
      vi.advanceTimersByTime(300);
    });

    // Search mode is active: the folder shows as a result row (trailing slash).
    const folderResult = screen.getByRole("button", { name: /src\// });
    fireEvent.click(folderResult);

    // No timer advance here. If exitTreeSearch only cleared the raw query, the
    // debounced value would still be "src" and search mode would persist. The
    // hook must now be called with an empty query (tree mode) right away.
    expect(
      useSearchMock.mock.calls.at(-1)?.[1],
      "revealing a folder must clear the debounced query immediately",
    ).toBe("");
  });

  it("returns to the tree view when the search query is cleared", () => {
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_search_clear_query",
      files: [file("src/App.tsx")],
      treeSearchResults: [file("abc/test.md")],
    });

    const searchBox = screen.getByRole("searchbox", { name: "Search all files" });

    fireEvent.change(searchBox, { target: { value: "test" } });
    act(() => {
      vi.advanceTimersByTime(300);
    });
    // Search mode is active — the flat result is visible
    expect(screen.getByText((t) => t.includes("abc/test.md"))).toBeInTheDocument();

    // Clear the query
    fireEvent.change(searchBox, { target: { value: "" } });
    act(() => {
      vi.advanceTimersByTime(300);
    });

    // Tree is back — the top-level src/ folder button is visible again
    expect(screen.getByRole("button", { name: /src\//i })).toBeInTheDocument();
    // Flat search result is gone
    expect(screen.queryByText("abc/test.md")).toBeNull();
  });

  it("shows 'Searching…' while the search request is in flight", () => {
    // Test FolderTree's loading state directly — this is the state FilesPanel
    // passes down when useWorkspaceFileSearch returns isFetching=true with no
    // prior data (the placeholder-data policy returns undefined until the
    // first response lands).  Testing FolderTree directly avoids the 300 ms
    // debounce and focuses on the component that owns the "Searching…" text.
    render(
      <TooltipProvider>
        <FolderTree
          files={[]}
          isLoading={false}
          isError={false}
          error={null}
          onFileSelect={vi.fn()}
          conversationId="conv_tree_search_loading"
          showHidden={false}
          changedFiles={[]}
          sort="alpha"
          searchQuery="test"
          searchResults={undefined}
          isSearching={true}
        />
      </TooltipProvider>,
    );

    // isSearching=true + searchResults=undefined → in-flight indicator
    expect(screen.getByText("Searching…")).toBeInTheDocument();
  });

  it("aligns content at the same indentation for sibling folders and files (VS Code style)", () => {
    // Regression test: the expand caret used to push folder content right
    // of file content, breaking the visible hierarchy. In the minimal VS Code
    // layout, a folder's chevron and a sibling file's icon share the same
    // leftmost content column, so both rows carry identical left indentation.
    useDirectoryMock.mockReturnValue(directoryResult());
    render(
      <TooltipProvider>
        <FolderTree
          files={[file("src/App.tsx"), file("README.md")]}
          isLoading={false}
          isError={false}
          error={null}
          onFileSelect={vi.fn()}
          conversationId="conv_tree_align"
          showHidden={false}
          changedFiles={[]}
          sort="alpha"
        />
      </TooltipProvider>,
    );

    // src/ (folder) and README.md (file) are both top-level → same depth, so
    // the chevron and the file icon start at the same x (BASE_PAD = 8px).
    // Both row types are a wrapper div carrying the indent, with the clickable
    // element nested inside — folders included, so the copy button can be a
    // sibling of the toggle rather than a button inside a button.
    const folderButton = screen.getByRole("button", { name: /src\//i });
    const folderRow = folderButton.closest("div");
    const fileRow = screen.getByText("README.md").closest("div");
    if (!folderRow || !fileRow) throw new Error("row container not found");
    expect(folderRow.style.paddingLeft).toBe(fileRow.style.paddingLeft);
    expect(folderRow.style.paddingLeft).toBe("8px");

    // The folder state and hover chevron share one icon slot, so neither
    // changes the name's indentation.
    expect(folderButton.querySelectorAll("svg")).toHaveLength(2);

    // A nested file (App.tsx, depth 1) is indented one INDENT_STEP further and
    // draws a vertical indent-guide line marking its ancestor level.
    const nestedRow = screen.getByText("App.tsx").closest("div");
    if (!nestedRow) throw new Error("nested file row not found");
    expect(nestedRow.style.paddingLeft).toBe("24px");
    const guides = nestedRow.querySelectorAll(":scope > span[aria-hidden].absolute");
    expect(guides).toHaveLength(1);
  });

  it("shows an empty-state message when the search returns no results", () => {
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_search_empty",
      files: [file("src/App.tsx")],
      treeSearchResults: [],
      isSearching: false,
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "zzznotfound" },
    });
    act(() => {
      vi.advanceTimersByTime(300);
    });

    expect(screen.getByText('No files match "zzznotfound"')).toBeInTheDocument();
  });

  it("clears the tree search query when switching to the Changed tab", () => {
    vi.useFakeTimers();

    const { rerender } = renderPanel({
      conversationId: "conv_tree_search_tab_clear",
      files: [file("src/App.tsx")],
      treeSearchResults: [file("abc/test.md")],
    });

    const searchBox = screen.getByRole("searchbox", { name: "Search all files" });
    fireEvent.change(searchBox, { target: { value: "test" } });
    expect(searchBox).toHaveValue("test");

    // Switch to Changed (flat) view — this triggers the useEffect that calls
    // setTreeSearch("") so returning to tree view starts with a blank query.
    rerender(
      <MemoryRouter initialEntries={["/c/conv_tree_search_tab_clear"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={true}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    // Switch back to Explore view
    rerender(
      <MemoryRouter initialEntries={["/c/conv_tree_search_tab_clear"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={false}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    // The search box must be empty — treeSearch was cleared by the useEffect
    // when flatView became true.  Using rerender() (not render()) keeps the
    // same component instance so state mutations are observable across renders.
    expect(screen.getByRole("searchbox", { name: "Search all files" })).toHaveValue("");
  });

  it("hides dotfile search results when showHidden is false", () => {
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_search_hidden",
      files: [],
      treeSearchResults: [file(".env"), file("src/main.py")],
      isSearching: false,
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "env" },
    });
    act(() => {
      vi.advanceTimersByTime(300);
    });

    // .env is a dotfile — must be hidden when showHidden=false
    expect(screen.queryByText((t) => t.includes(".env"))).toBeNull();
    // Non-hidden results are still visible
    expect(screen.getByText((t) => t.includes("src/main.py"))).toBeInTheDocument();
  });

  it("shows a search error message when the search request fails", () => {
    // Test FolderTree's error state directly — FilesPanel passes isSearchError
    // and searchError down when treeSearchQuery.isError is true.  Using a
    // direct render bypasses the debounce and focuses on the error branch.
    render(
      <TooltipProvider>
        <FolderTree
          files={[]}
          isLoading={false}
          isError={false}
          error={null}
          onFileSelect={vi.fn()}
          conversationId="conv_tree_search_error"
          showHidden={false}
          changedFiles={[]}
          sort="alpha"
          searchQuery="test"
          searchResults={undefined}
          isSearching={false}
          isSearchError={true}
          searchError={new Error("503 Service Unavailable")}
        />
      </TooltipProvider>,
    );
    // isSearchError=true → destructive error message, not "no matches"
    expect(screen.getByText(/Search failed:.*503/)).toBeInTheDocument();
    expect(screen.queryByText(/No files match/)).toBeNull();
  });

  it("passes the debounced query to useWorkspaceFileSearch after 300ms", () => {
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_search_wiring",
      files: [file("src/App.tsx")],
      treeSearchResults: [],
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "wired" },
    });

    // Before the debounce fires, debouncedTreeSearch is still "" — the hook
    // must not yet have been called with "wired".
    expect(useSearchMock.mock.calls.some(([, q]) => q === "wired")).toBe(false);

    // Advance past the 300ms debounce threshold
    act(() => {
      vi.advanceTimersByTime(300);
    });

    // debouncedTreeSearch has now updated to "wired" — FilesPanel re-renders
    // and calls useWorkspaceFileSearch with the debounced value.  This
    // confirms the hook is wired to debouncedTreeSearch, not the raw input.
    expect(
      useSearchMock.mock.calls.some(
        ([convId, q]) => convId === "conv_tree_search_wiring" && q === "wired",
      ),
    ).toBe(true);
  });

  it("reveals the include/exclude glob inputs when the filters toggle is clicked", () => {
    renderPanel({
      conversationId: "conv_tree_filters_toggle",
      files: [file("src/App.tsx")],
      treeSearchResults: [],
    });

    // Hidden by default — the toggle starts collapsed.
    expect(screen.queryByRole("textbox", { name: "files to include" })).toBeNull();

    const preferences = screen.getByRole("button", { name: "Show search filters" });
    expect(preferences).toHaveAttribute("data-size", "icon-sm");
    expect(preferences).not.toHaveAttribute("title");
    fireEvent.click(preferences);

    // Both glob inputs become visible after the toggle is opened.
    expect(screen.getByRole("textbox", { name: "files to include" })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "files to exclude" })).toBeInTheDocument();
  });

  it("passes the include glob to useWorkspaceFileSearch alongside the query", () => {
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_include",
      files: [file("src/App.tsx")],
      treeSearchResults: [file("src/main.py")],
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "main" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Show search filters" }));
    fireEvent.change(screen.getByRole("textbox", { name: "files to include" }), {
      target: { value: "*.py" },
    });
    act(() => {
      vi.advanceTimersByTime(300);
    });

    // Both the text query (2nd arg) and the include glob (3rd arg) reach the
    // hook; a missing include wiring would leave the 3rd arg "".
    expect(
      useSearchMock.mock.calls.some(
        ([convId, q, include]) =>
          convId === "conv_tree_include" && q === "main" && include === "*.py",
      ),
    ).toBe(true);
  });

  it("passes the exclude glob to useWorkspaceFileSearch alongside the query", () => {
    vi.useFakeTimers();

    renderPanel({
      conversationId: "conv_tree_exclude",
      files: [file("src/App.tsx")],
      treeSearchResults: [],
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "main" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Show search filters" }));
    fireEvent.change(screen.getByRole("textbox", { name: "files to exclude" }), {
      target: { value: "**/node_modules" },
    });
    act(() => {
      vi.advanceTimersByTime(300);
    });

    // Both the text query (2nd arg) and the exclude glob (4th arg) reach the
    // hook; a missing exclude wiring would leave the 4th arg "".
    expect(
      useSearchMock.mock.calls.some(
        ([convId, q, , exclude]) =>
          convId === "conv_tree_exclude" && q === "main" && exclude === "**/node_modules",
      ),
    ).toBe(true);
  });

  it("clears the include/exclude filters when switching to the Changed tab", () => {
    const { rerender } = renderPanel({
      conversationId: "conv_tree_filters_tab_clear",
      files: [file("src/App.tsx")],
      treeSearchResults: [],
    });

    fireEvent.click(screen.getByRole("button", { name: "Show search filters" }));
    fireEvent.change(screen.getByRole("textbox", { name: "files to include" }), {
      target: { value: "*.ts" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "files to exclude" }), {
      target: { value: "**/node_modules" },
    });
    expect(screen.getByRole("textbox", { name: "files to include" })).toHaveValue("*.ts");
    expect(screen.getByRole("textbox", { name: "files to exclude" })).toHaveValue(
      "**/node_modules",
    );

    // Switch to Changed (flat) view — the useEffect resets the glob filters.
    rerender(
      <MemoryRouter initialEntries={["/c/conv_tree_filters_tab_clear"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={true}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    // Switch back to Explore — the toggle stays open (UI preference persists)
    // but both filter inputs must be empty again (the values were cleared).
    rerender(
      <MemoryRouter initialEntries={["/c/conv_tree_filters_tab_clear"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={false}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByRole("textbox", { name: "files to include" })).toHaveValue("");
    expect(screen.getByRole("textbox", { name: "files to exclude" })).toHaveValue("");
  });
});

describe("FilesPanel sort control", () => {
  it("renders the sort selector in the All (tree) view", () => {
    // Sort applies to the All tree too, not just the Changed list (trigger is
    // labeled "Sort: <active>").
    renderPanel({
      conversationId: "conv_all_sort",
      files: [file("a.txt")],
      flatView: false,
    });
    const sort = screen.getByRole("button", { name: /^Sort:/ });
    expect(sort).toBeInTheDocument();
    expect(sort).toHaveAttribute("data-size", "sm");
    expect(sort).toHaveClass("gap-[2px]");
    expect(sort).not.toHaveAttribute("title");
    expect(sort).toHaveTextContent("Last edited");
    expect(sort).not.toHaveTextContent("Sort:");
    expect(sort.querySelector(".lucide-arrow-down-up")).not.toBeNull();
    expect(sort.querySelector(".lucide-file-clock")).toBeNull();
    const filter = screen.getByRole("button", { name: "Show search filters" });
    expect(sort.compareDocumentPosition(filter) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const visibility = screen.getByRole("button", { name: "Show hidden files" });
    expect(
      filter.compareDocumentPosition(visibility) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

describe("FilesPanel scroll position persistence", () => {
  function renderAndGetScrollSection(conversationId: string, files: WorkspaceFile[]) {
    const result = renderPanel({ conversationId, files });
    const section = result.container.querySelector("section");
    if (!section) throw new Error("scroll section not found");
    return { result, section };
  }

  it("windows the Changes list against the same scroll container", () => {
    const { container } = renderPanel({
      conversationId: "conv_scroll_changes",
      flatView: true,
      files: [],
      changedFiles: [changedFile("src/app.ts")],
    });

    const section = container.querySelector("section");
    expect(section).not.toBeNull();
    expect(vi.mocked(useVirtualizer).mock.lastCall?.[0].getScrollElement()).toBe(section);
  });

  it("restores the saved scroll position when returning to a conversation", () => {
    const files = Array.from({ length: 50 }, (_, i) => file(`file-${i}.ts`));

    // Scroll in conversation A, then leave it.
    const a = renderAndGetScrollSection("conv_scroll_a", files);
    a.section.scrollTop = 120;
    fireEvent.scroll(a.section);
    a.result.unmount();

    // Conversation B starts at the top, unaffected by A's position.
    const b = renderAndGetScrollSection("conv_scroll_b", files);
    expect(b.section.scrollTop).toBe(0);
    b.result.unmount();

    // Returning to A restores its saved position.
    const back = renderAndGetScrollSection("conv_scroll_a", files);
    expect(back.section.scrollTop).toBe(120);
  });

  it("does not let the loading clamp overwrite the saved position", async () => {
    const files = Array.from({ length: 50 }, (_, i) => file(`file-${i}.ts`));
    const conversationId = "conv_scroll_clamp";

    // Scroll in the conversation, then leave it.
    const first = renderAndGetScrollSection(conversationId, files);
    first.section.scrollTop = 120;
    fireEvent.scroll(first.section);
    first.result.unmount();

    // Revisit while the queries are still disabled (environment pending):
    // data is undefined — not "loading" — and the short placeholder content
    // clamps scrollTop to 0, which fires a scroll event.
    const pending = {
      data: undefined,
      error: null,
      isError: false,
      isLoading: false,
    };
    useAllFilesMock.mockReturnValue(pending as unknown as ReturnType<typeof useWorkspaceAllFiles>);
    useChangedFilesMock.mockReturnValue(
      pending as unknown as ReturnType<typeof useWorkspaceChangedFiles>,
    );
    useDirectoryMock.mockReturnValue(directoryResult());
    useEnvironmentMock.mockReturnValue(environmentResult(null));
    useSearchMock.mockReturnValue(searchResult());
    const view = render(panelAt(conversationId));
    const section = view.container.querySelector("section");
    if (!section) throw new Error("scroll section not found");
    section.scrollTop = 0;
    fireEvent.scroll(section);

    // Files arrive: the saved position survives the clamp and is restored.
    useAllFilesMock.mockReturnValue(allFilesResult(files));
    useChangedFilesMock.mockReturnValue(changedFilesResult([]));
    view.rerender(panelAt(conversationId));
    expect(section.scrollTop).toBe(120);

    // Let the restore's animation-frame loop settle (jsdom has no layout, so
    // the target is never "reachable" — the loop runs until its time budget
    // expires), then user scrolls are saved again.
    const expired = performance.now() + SCROLL_RESTORE_BUDGET_MS + 1;
    vi.spyOn(performance, "now").mockReturnValue(expired);
    await act(
      () =>
        new Promise((resolve) => {
          requestAnimationFrame(() => resolve(undefined));
        }),
    );
    vi.mocked(performance.now).mockRestore();
    section.scrollTop = 40;
    fireEvent.scroll(section);
    view.unmount();
    const back = renderAndGetScrollSection(conversationId, files);
    expect(back.section.scrollTop).toBe(40);
  });
});

describe("FolderTree expanded state across conversation switches", () => {
  function renderTree(conversationId: string, files: WorkspaceFile[]) {
    useDirectoryMock.mockReturnValue(directoryResult());
    const tree = (id: string) => (
      <TooltipProvider>
        <FolderTree
          files={files}
          isLoading={false}
          isError={false}
          error={null}
          onFileSelect={vi.fn()}
          conversationId={id}
          showHidden={false}
          changedFiles={[]}
          sort="alpha"
        />
      </TooltipProvider>
    );
    const view = render(tree(conversationId));
    return { view, tree };
  }

  it("re-syncs expanded folders when switching conversations without remounting", () => {
    vi.useFakeTimers();
    const files = [file("src/App.tsx"), file("README.md")];
    const { view, tree } = renderTree("conv_tree_resync_a", files);

    // Collapse src/ in conversation A (expanded by default).
    expect(screen.getByText("App.tsx")).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: /src\// }));
    act(() => vi.advanceTimersByTime(180));
    expect(screen.queryByText("App.tsx")).toBeNull();

    // Switch to conversation B in place: defaults apply, src/ is expanded.
    view.rerender(tree("conv_tree_resync_b"));
    expect(screen.getByText("App.tsx")).toBeDefined();

    // Switch back to A in place: its collapsed state is restored.
    view.rerender(tree("conv_tree_resync_a"));
    expect(screen.queryByText("App.tsx")).toBeNull();
  });
});

describe("FilesPanel browse location", () => {
  const CONFINED = {
    unconfined: false,
    roots: [{ path: "/opt/work/proj", access: "write", origin: "cwd" }],
  };
  const UNCONFINED = {
    unconfined: true,
    roots: [{ path: "/opt/work/proj", access: "write", origin: "cwd" }],
  };

  it("keeps the typed field but no picker when the session has nowhere else to go", () => {
    // A confined agent can only ever see its workspace, so the directory
    // picker must not appear -- but the path can still be typed or pasted.
    renderPanel({
      conversationId: "conv_confined",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: CONFINED,
    });

    expect(screen.getByTestId("browse-location-path")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Browse folders" })).toBeNull();
    expect(screen.getByRole("button", { name: "Go to parent folder" })).toBeDisabled();
  });

  it("shows the full path, clickable, when the session is unconfined", () => {
    renderPanel({
      conversationId: "conv_unconfined",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED,
    });

    // The whole path, not just the basename -- the point of the control is to
    // tell you where you are before you decide to go elsewhere.
    const trigger = screen.getByTestId("browse-location-path");
    expect(trigger).toHaveTextContent("/opt/work/proj");
    expect(trigger).toHaveClass("cursor-pointer", "hover:bg-muted");
    expect(trigger).not.toHaveClass("hover:bg-accent");
  });

  it("navigates up one level with an icon-sm back button", () => {
    renderPanel({
      conversationId: "conv_parent_folder",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED,
    });

    const back = screen.getByRole("button", { name: "Go to parent folder" });
    expect(back).toHaveAttribute("data-size", "icon-sm");
    fireEvent.click(back);

    expect(useAllFilesMock).toHaveBeenLastCalledWith(
      "conv_parent_folder",
      expect.anything(),
      "/opt/work",
    );
  });

  it("opens a file at an absolute browse location by its absolute path", () => {
    // Regression: after navigating OUTSIDE the workspace (e.g. /etc), the tree
    // lists files by bare name relative to that location. Opening one must
    // hand the viewer the file's ABSOLUTE path (/etc/hosts) -- otherwise the
    // viewer looks the bare name up under the workspace root and 404s.
    const onFileSelect = vi.fn();
    renderPanel({
      conversationId: "conv_open_abs",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED,
      onFileSelect,
    });

    // Re-rooting to /etc swaps the listing for one whose file is bare-named.
    useAllFilesMock.mockImplementation((_id: unknown, _opts: unknown, location?: string) =>
      location === "/etc" ? allFilesResult([file("hosts")]) : allFilesResult([]),
    );
    fireEvent.click(screen.getByRole("button", { name: "Browse folders" }));
    fireEvent.click(screen.getByTestId("stub-picker-navigate"));
    fireEvent.click(screen.getByTestId("stub-picker-confirm"));

    fireEvent.click(screen.getByText("hosts"));

    expect(onFileSelect).toHaveBeenCalledWith("/etc/hosts");
  });

  it("re-roots both the tree and search when a directory is picked", () => {
    // The bug this feature fixes is a tree showing one directory while search
    // reports on another, so both queries must move together.
    renderPanel({
      conversationId: "conv_reroot",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED,
    });

    fireEvent.click(screen.getByRole("button", { name: "Browse folders" }));
    fireEvent.click(screen.getByTestId("stub-picker-navigate"));
    expect(useAllFilesMock).not.toHaveBeenLastCalledWith("conv_reroot", expect.anything(), "/etc");
    fireEvent.click(screen.getByTestId("stub-picker-confirm"));

    expect(useAllFilesMock).toHaveBeenLastCalledWith("conv_reroot", expect.anything(), "/etc");
    expect(useSearchMock).toHaveBeenLastCalledWith(
      "conv_reroot",
      "",
      "",
      "",
      expect.anything(),
      "/etc",
    );

    const reset = screen.getByRole("button", { name: "Back to working folder" });
    expect(reset.compareDocumentPosition(screen.getByTestId("browse-location-path"))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    fireEvent.click(reset);
    expect(useAllFilesMock).toHaveBeenLastCalledWith("conv_reroot", expect.anything(), "");
    expect(screen.queryByRole("button", { name: "Back to working folder" })).toBeNull();
  });

  it("restores the browsed location across unmount/remount (file-viewer round trip)", () => {
    // Opening a file swaps the panel for the FileViewer, unmounting it.
    // Closing the viewer must land back in the directory the file was opened
    // from, not snap to the workspace root.
    const first = renderPanel({
      conversationId: "conv_viewer_roundtrip",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED,
    });
    fireEvent.click(screen.getByRole("button", { name: "Browse folders" }));
    fireEvent.click(screen.getByTestId("stub-picker-navigate"));
    fireEvent.click(screen.getByTestId("stub-picker-confirm"));
    expect(useAllFilesMock).toHaveBeenLastCalledWith(
      "conv_viewer_roundtrip",
      expect.anything(),
      "/etc",
    );

    first.unmount();
    renderPanel({
      conversationId: "conv_viewer_roundtrip",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED,
    });

    expect(useAllFilesMock).toHaveBeenLastCalledWith(
      "conv_viewer_roundtrip",
      expect.anything(),
      "/etc",
    );
  });

  it("keeps a remembered location scoped to its own conversation", () => {
    // The cache must not leak one session's directory into another: a
    // different conversation opens at ITS root, exactly as before.
    const first = renderPanel({
      conversationId: "conv_loc_owner",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED,
    });
    fireEvent.click(screen.getByRole("button", { name: "Browse folders" }));
    fireEvent.click(screen.getByTestId("stub-picker-navigate"));
    fireEvent.click(screen.getByTestId("stub-picker-confirm"));
    first.unmount();

    renderPanel({
      conversationId: "conv_loc_other",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED,
    });

    expect(useAllFilesMock).toHaveBeenLastCalledWith("conv_loc_other", expect.anything(), "");
  });

  it("browses a folder revealed from chat, live and on its next mount", () => {
    vi.useFakeTimers();
    const first = renderPanel({
      conversationId: "conv_reveal",
      files: [],
      workingDir: "/home/user/proj",
      reachable: CONFINED,
    });
    const search = screen.getByRole("searchbox", { name: "Search all files" });
    fireEvent.change(search, { target: { value: "touch" } });
    act(() => vi.advanceTimersByTime(300));
    expect(useSearchMock).toHaveBeenLastCalledWith(
      "conv_reveal",
      "touch",
      "",
      "",
      { enabled: true },
      "",
    );

    act(() => revealFolderInFilesPanel("conv_reveal", "/home/user/proj/experimental/data"));
    expect(useAllFilesMock).toHaveBeenLastCalledWith(
      "conv_reveal",
      expect.anything(),
      "experimental/data",
    );
    expect(search).toHaveValue("");
    expect(useSearchMock).toHaveBeenLastCalledWith(
      "conv_reveal",
      "",
      "",
      "",
      { enabled: false },
      "experimental/data",
    );
    act(() => revealFolderInFilesPanel("conv_reveal_other", "/home/user/proj/docs"));
    expect(useAllFilesMock).toHaveBeenLastCalledWith(
      "conv_reveal",
      expect.anything(),
      "experimental/data",
    );

    first.unmount();
    revealFolderInFilesPanel("conv_reveal", "/home/user/proj/docs");
    renderPanel({
      conversationId: "conv_reveal",
      files: [],
      workingDir: "/home/user/proj",
      reachable: CONFINED,
    });
    expect(useAllFilesMock).toHaveBeenLastCalledWith("conv_reveal", expect.anything(), "docs");
  });

  it("surfaces a refused location instead of an empty tree", () => {
    // An empty tree reads as "this directory is empty", which is a different
    // fact from "you may not look here".
    const err = new PathUnreachableError("Path '/etc' is outside this session's reach", [
      "/opt/work/proj",
    ]);
    useAllFilesMock.mockReturnValue({
      data: undefined,
      error: err,
      isError: true,
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceAllFiles>);
    useChangedFilesMock.mockReturnValue(changedFilesResult([]));
    useDirectoryMock.mockReturnValue(directoryResult());
    useEnvironmentMock.mockReturnValue(environmentResult("/opt/work/proj", CONFINED));
    useSearchMock.mockReturnValue(searchResult(undefined, false));

    render(
      <MemoryRouter initialEntries={["/c/conv_refused"]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FilesPanel
                sort="recent"
                onSortChange={vi.fn()}
                flatView={false}
                onFileSelect={vi.fn()}
                showHidden={false}
                onShowHiddenChange={vi.fn()}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    // The refusal rides the location bar's error line even though the
    // confined branch has no picker.
    expect(screen.getByTestId("browse-location-error")).toHaveTextContent(
      "Path '/etc' is outside this session's reach. Reachable: /opt/work/proj",
    );
  });
});

describe("FilesPanel browse permission", () => {
  const UNCONFINED_REACH = {
    unconfined: true,
    roots: [{ path: "/opt/work/proj", access: "write", origin: "cwd" }],
  };

  afterEach(() => {
    // Restore the suite default (owner) — `vi.clearAllMocks` clears calls but
    // keeps an implementation set via mockReturnValue, which would leak.
    vi.mocked(useSession).mockReturnValue({
      session: { hostId: "host_test" },
    } as unknown as ReturnType<typeof useSession>);
  });

  it("offers no folder picker to a collaborator who is not the session owner", () => {
    // `reachable` describes what the ENVIRONMENT can reach and is identical
    // for every viewer, so it cannot decide this on its own. Everything past
    // the workspace is the owner's own machine: a collaborator's browse is
    // refused 403, and the picker itself reads the owner-scoped host
    // filesystem endpoint — so the picker would open onto an error. Typing a
    // path is still allowed; the server gates what it may read.
    vi.mocked(useSession).mockReturnValue({
      session: { hostId: "host_test", permissionLevel: 2 },
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({
      conversationId: "conv_collaborator",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED_REACH,
    });

    expect(screen.getByTestId("browse-location-path")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Browse folders" })).toBeNull();
  });

  it("keeps the control for the session owner", () => {
    vi.mocked(useSession).mockReturnValue({
      session: { hostId: "host_test", permissionLevel: 4 },
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({
      conversationId: "conv_owner",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED_REACH,
    });

    expect(screen.getByTestId("browse-location-path")).toBeInTheDocument();
  });

  it("keeps the control when the level is unknown (single-user)", () => {
    // A single-user local server reports no level at all. Treating that as
    // "not the owner" would remove browsing from the ONLY user.
    vi.mocked(useSession).mockReturnValue({
      session: { hostId: "host_test", permissionLevel: null },
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({
      conversationId: "conv_single_user",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED_REACH,
    });

    expect(screen.getByTestId("browse-location-path")).toBeInTheDocument();
  });
});

describe("FilesPanel header copy path", () => {
  const UNCONFINED_REACH = {
    unconfined: true,
    roots: [{ path: "/opt/work/proj", access: "write", origin: "cwd" }],
  };

  it("copies the working folder's absolute path from the header", () => {
    renderPanel({
      conversationId: "conv_copy_header",
      files: [],
      workingDir: "/opt/work/proj",
    });

    fireEvent.click(screen.getByRole("button", { name: "Copy folder path: proj" }));

    // The header copies the ABSOLUTE path -- pasting a basename would be
    // useless, and the header is the one place the full path is on screen.
    expect(copyTextMock).toHaveBeenCalledWith("/opt/work/proj");
  });

  it("refreshes the current tree after the copy control", async () => {
    renderPanel({
      conversationId: "conv_refresh_files",
      files: [dir("src")],
      workingDir: "/opt/work/proj",
    });

    const copy = screen.getByRole("button", { name: "Copy folder path: proj" });
    const refresh = screen.getByRole("button", { name: "Refresh files" });
    expect(refresh).toHaveAttribute("data-size", "icon-sm");
    expect(copy.compareDocumentPosition(refresh) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    fireEvent.click(refresh);

    await waitFor(() => expect(allFilesRefetchMock).toHaveBeenCalledTimes(1));
    expect(changedFilesRefetchMock).toHaveBeenCalledTimes(1);
    expect(useDirectoriesMock).toHaveBeenLastCalledWith(
      "conv_refresh_files",
      expect.any(Array),
      "",
      1,
    );
  });

  it("copies the browsed directory after navigating away from the workspace", () => {
    // The header tracks wherever the panel is pointed, so the copy must
    // follow it rather than pinning to the session's workspace.
    renderPanel({
      conversationId: "conv_copy_browsed",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: UNCONFINED_REACH,
    });

    fireEvent.click(screen.getByRole("button", { name: "Browse folders" }));
    fireEvent.click(screen.getByTestId("stub-picker-navigate"));
    fireEvent.click(screen.getByTestId("stub-picker-confirm"));

    fireEvent.click(screen.getByRole("button", { name: "Copy folder path: etc" }));

    expect(copyTextMock).toHaveBeenCalledWith("/etc");
  });
});

describe("FilesPanel double-click navigation", () => {
  it("re-roots from a double-clicked folder and asks the server relatively", () => {
    // The wire form is the point. A subfolder of the workspace must be
    // requested relative, because the server authorizes an absolute location
    // at OWNER level -- sending "/opt/work/proj/src" would 403 every
    // collaborator browsing a folder they can already list.
    renderPanel({
      conversationId: "conv_dblclick",
      flatView: false,
      files: [file("src/App.tsx")],
      workingDir: "/opt/work/proj",
    });

    useAllFilesMock.mockClear();
    fireEvent.doubleClick(screen.getByRole("button", { name: "src/" }));

    expect(useAllFilesMock).toHaveBeenCalledWith("conv_dblclick", { enabled: true }, "src");
    // The header still names the absolute directory the user is standing in.
    expect(screen.getByTestId("browse-location-path")).toHaveTextContent("/opt/work/proj/src");
  });

  it("re-attaches the browsed folder when opening a file the tree named", () => {
    // Tree paths are relative to where the tree is rooted, but the viewer
    // resolves against the workspace root -- so after navigating into a
    // folder, handing it the bare name would open the wrong file (or none).
    const onFileSelect = vi.fn();
    renderPanel({
      conversationId: "conv_open_after_nav",
      flatView: false,
      files: [file("src/App.tsx")],
      workingDir: "/opt/work/proj",
      onFileSelect,
    });

    // Re-rooting swaps the listing for one relative to the NEW root, which is
    // why the bare name reaches the panel in the first place.
    useAllFilesMock.mockImplementation((_id: unknown, _opts: unknown, location?: string) =>
      location === "src"
        ? allFilesResult([file("App.tsx")])
        : allFilesResult([file("src/App.tsx")]),
    );

    fireEvent.doubleClick(screen.getByRole("button", { name: "src/" }));
    fireEvent.click(screen.getByText("App.tsx"));

    expect(onFileSelect).toHaveBeenCalledWith("src/App.tsx");
  });
});

describe("FilesPanel typed location path", () => {
  const UNCONFINED = {
    unconfined: true,
    roots: [{ path: "/opt/work/proj", access: "write", origin: "cwd" }],
  };
  const CONFINED = {
    unconfined: false,
    roots: [{ path: "/opt/work/proj", access: "write", origin: "cwd" }],
  };

  function renderTypedPanel({
    conversationId,
    onFileSelect = vi.fn(),
    reachable = UNCONFINED,
  }: {
    conversationId: string;
    onFileSelect?: (path: string) => void;
    reachable?: typeof UNCONFINED | typeof CONFINED;
  }) {
    typedOpenFileMock.mockReset();
    useAllFilesMock.mockReturnValue(allFilesResult([]));
    useChangedFilesMock.mockReturnValue(changedFilesResult([]));
    useDirectoryMock.mockReturnValue(directoryResult());
    useEnvironmentMock.mockReturnValue(environmentResult("/opt/work/proj", reachable));
    useSearchMock.mockReturnValue(searchResult());

    return render(
      <MemoryRouter initialEntries={[`/c/${conversationId}`]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <FileViewerContext.Provider value={TYPED_VIEWER}>
                <FilesPanel
                  sort="recent"
                  onSortChange={vi.fn()}
                  flatView={false}
                  onFileSelect={onFileSelect}
                  showHidden={false}
                  onShowHiddenChange={vi.fn()}
                />
              </FileViewerContext.Provider>
            }
          />
        </Routes>
      </MemoryRouter>,
    );
  }

  function enterPath(text: string) {
    fireEvent.click(screen.getByTestId("browse-location-path"));
    const input = screen.getByRole("textbox", { name: "File or folder path" });
    fireEvent.change(input, { target: { value: text } });
    fireEvent.keyDown(input, { key: "Enter" });
  }

  afterEach(() => {
    // Restore the suite default (owner) — a mockReturnValue set per test
    // would otherwise leak into later suites.
    vi.mocked(useSession).mockReturnValue({
      session: { hostId: "host_test" },
    } as unknown as ReturnType<typeof useSession>);
  });

  it("browses to a folder typed as a path", async () => {
    renderTypedPanel({ conversationId: "conv_typed_dir" });
    fetchAllFilesMock.mockResolvedValue({ available: true, data: [dir("src")], truncated: false });

    enterPath("src");

    // The root listing holds the entry; the panel then re-roots relatively,
    // the same wire form a double-click uses.
    await waitFor(() => expect(fetchAllFilesMock).toHaveBeenCalledWith("conv_typed_dir", ""));
    await waitFor(() =>
      expect(useAllFilesMock).toHaveBeenLastCalledWith("conv_typed_dir", expect.anything(), "src"),
    );
    expect(typedOpenFileMock).not.toHaveBeenCalled();
    expect(screen.getByTestId("browse-location-path")).toHaveTextContent("/opt/work/proj/src");
  });

  it("browses the filesystem root when the owner types /", async () => {
    renderTypedPanel({ conversationId: "conv_typed_root" });

    enterPath("/");

    // "/" is a root, not a folder to look up: the panel re-roots to it, sent
    // absolute because it lies outside the workspace.
    await waitFor(() =>
      expect(useAllFilesMock).toHaveBeenLastCalledWith("conv_typed_root", expect.anything(), "/"),
    );
    expect(fetchAllFilesMock).not.toHaveBeenCalled();
    expect(typedOpenFileMock).not.toHaveBeenCalled();
  });

  it.each([
    ["workspace-relative", "conv_typed_slash_rel", "report/sub/"],
    ["absolute", "conv_typed_slash_abs", "/opt/work/proj/report/sub/"],
  ])("browses a %s folder path with a trailing slash", async (_label, conversationId, typed) => {
    renderTypedPanel({ conversationId });
    fetchAllFilesMock.mockResolvedValue({ available: true, data: [dir("sub")], truncated: false });

    enterPath(typed);

    await waitFor(() => expect(fetchAllFilesMock).toHaveBeenCalledWith(conversationId, "report"));
    await waitFor(() =>
      expect(useAllFilesMock).toHaveBeenLastCalledWith(
        conversationId,
        expect.anything(),
        "report/sub",
      ),
    );
    expect(typedOpenFileMock).not.toHaveBeenCalled();
  });

  it.each([
    ["workspace-relative", "src/App.tsx:12"],
    ["absolute", "/opt/work/proj/src/App.tsx:12"],
    ["home-relative", "~/proj/src/App.tsx:12"],
  ])("opens a %s file path at its cited line", async (_label, typed) => {
    renderTypedPanel({ conversationId: "conv_typed_file" });
    fetchAllFilesMock.mockResolvedValue({
      available: true,
      data: [file("App.tsx")],
      truncated: false,
    });

    enterPath(typed);

    await waitFor(() =>
      expect(typedOpenFileMock).toHaveBeenCalledWith("src/App.tsx", { line: 12 }),
    );
    expect(screen.queryByRole("textbox", { name: "File or folder path" })).toBeNull();
  });

  it("reports a missing path inline and keeps the typed text", async () => {
    renderTypedPanel({ conversationId: "conv_typed_missing" });
    fetchAllFilesMock.mockResolvedValue({ available: true, data: [], truncated: false });

    enterPath("nope/x.md");

    await waitFor(() =>
      expect(screen.getByTestId("browse-location-error")).toHaveTextContent("Not found: nope/x.md"),
    );
    expect(screen.getByRole("textbox", { name: "File or folder path" })).toHaveValue("nope/x.md");
    expect(typedOpenFileMock).not.toHaveBeenCalled();
  });

  it("treats an absent parent folder as not found", async () => {
    renderTypedPanel({ conversationId: "conv_typed_absent" });
    fetchAllFilesMock.mockResolvedValue({ available: false, data: [], truncated: false });

    enterPath("gone/x.md");

    await waitFor(() =>
      expect(screen.getByTestId("browse-location-error")).toHaveTextContent("Not found: gone/x.md"),
    );
  });

  it("surfaces the reachable roots when the path is refused", async () => {
    renderTypedPanel({ conversationId: "conv_typed_refused" });
    fetchAllFilesMock.mockRejectedValue(
      new PathUnreachableError("Path '/etc' is outside this session's reach", ["/opt/work/proj"]),
    );

    enterPath("/etc/hosts");

    await waitFor(() =>
      expect(screen.getByTestId("browse-location-error")).toHaveTextContent(
        "Path '/etc' is outside this session's reach. Reachable: /opt/work/proj",
      ),
    );
  });

  it("opens a path the truncated parent page may have missed", async () => {
    renderTypedPanel({ conversationId: "conv_typed_truncated" });
    fetchAllFilesMock.mockResolvedValue({ available: true, data: [], truncated: true });

    enterPath("deep/thing.md:3");

    await waitFor(() =>
      expect(typedOpenFileMock).toHaveBeenCalledWith("deep/thing.md", { line: 3 }),
    );
    expect(screen.queryByTestId("browse-location-error")).toBeNull();
    expect(screen.queryByRole("textbox", { name: "File or folder path" })).toBeNull();
  });

  it("reports a runner that cannot answer right now", async () => {
    renderTypedPanel({ conversationId: "conv_typed_offline" });
    fetchAllFilesMock.mockRejectedValue(new RunnerOfflineError());

    enterPath("a/b.md");

    await waitFor(() =>
      expect(screen.getByTestId("browse-location-error")).toHaveTextContent(
        "Couldn't check a/b.md right now",
      ),
    );
  });

  it("accepts a typed path from a confined viewer", async () => {
    vi.mocked(useSession).mockReturnValue({
      session: { hostId: "host_test", permissionLevel: 2 },
    } as unknown as ReturnType<typeof useSession>);
    renderTypedPanel({ conversationId: "conv_typed_confined", reachable: CONFINED });
    fetchAllFilesMock.mockResolvedValue({
      available: true,
      data: [file("App.tsx")],
      truncated: false,
    });

    enterPath("src/App.tsx");

    await waitFor(() => expect(typedOpenFileMock).toHaveBeenCalledWith("src/App.tsx", undefined));
    expect(screen.queryByRole("button", { name: "Browse folders" })).toBeNull();
  });
});

describe("FilesPanel activeFilePath highlighting", () => {
  it.each([
    ["workspace-relative", "src/App.tsx", "conv_active_rel"],
    ["host-absolute", "/opt/work/omnigent/fork/demo/src/App.tsx", "conv_active_abs"],
  ])(
    "highlights the active %s file at workspace root and inside a subfolder",
    (_label, openPath, conversationId) => {
      const root = "/opt/work/omnigent/fork/demo";
      useAllFilesMock.mockImplementation((_id, _opts, location) =>
        location === "src"
          ? allFilesResult([file("App.tsx"), file("other.ts")])
          : allFilesResult([dir("src"), file("src/App.tsx"), file("README.md")]),
      );
      useChangedFilesMock.mockReturnValue(changedFilesResult([]));
      useDirectoryMock.mockReturnValue(directoryResult());
      useEnvironmentMock.mockReturnValue(environmentResult(root));
      useSearchMock.mockReturnValue(searchResult([]));

      render(panelAt(conversationId, { activeFilePath: openPath }));
      fireEvent.click(screen.getByRole("button", { name: "src/" }));
      const appRowAtRoot = screen.getByRole("button", { name: "App.tsx" });
      expect(appRowAtRoot).toHaveAttribute("aria-current", "page");
      expect(appRowAtRoot.closest("[data-active]")).toHaveAttribute("data-active", "true");

      act(() => revealFolderInFilesPanel(conversationId, `${root}/src`));
      const appRowInSubfolder = screen.getByRole("button", { name: "App.tsx" });
      expect(appRowInSubfolder).toHaveAttribute("aria-current", "page");
      expect(screen.getByRole("button", { name: "other.ts" })).not.toHaveAttribute("aria-current");
    },
  );
});

describe("FilesPanel tree split layout", () => {
  const document = (overrides: Partial<SessionDocument> = {}): SessionDocument => ({
    sessionId: "conv_layout",
    title: "Layout session",
    path: "docs/Guide.md",
    itemId: "item_1",
    createdAt: Math.floor(new Date(2026, 7, 20, 10, 0).getTime() / 1000),
    source: "open",
    ...overrides,
  });

  it("keeps the path bar above the two layers and toggles each with aria-expanded", () => {
    useSessionDocumentsMock.mockReturnValue({
      ...emptyDocumentsResult(),
      documents: [document()],
    });
    renderPanel({
      conversationId: "conv_layout",
      files: [file("docs/Guide.md")],
      workingDir: "/opt/work/proj",
    });

    expect(useSessionDocumentsMock).toHaveBeenCalledWith("conv_layout");
    const pathBar = screen.getByTestId("browse-location-path");
    const directory = screen.getByRole("button", { name: "Directory" });
    const documents = screen.getByRole("button", { name: /Session documents/ });
    expect(directory).toHaveAttribute("aria-expanded", "true");
    expect(documents).toHaveAttribute("aria-expanded", "true");
    expect(documents).toHaveTextContent("1");
    expect(
      pathBar.compareDocumentPosition(directory) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      pathBar.compareDocumentPosition(documents) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    fireEvent.click(directory);
    expect(directory).toHaveAttribute("aria-expanded", "true");
    expect(documents).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByRole("searchbox", { name: "Search all files" })).toBeInTheDocument();
    expect(screen.queryByRole("searchbox", { name: "Session documents" })).toBeNull();

    fireEvent.click(directory);
    expect(directory).toHaveAttribute("aria-expanded", "true");
    expect(documents).toHaveAttribute("aria-expanded", "true");

    fireEvent.click(documents);
    expect(directory).toHaveAttribute("aria-expanded", "false");
    expect(documents).toHaveAttribute("aria-expanded", "true");
    expect(screen.queryByRole("searchbox", { name: "Search all files" })).toBeNull();
    expect(screen.getByRole("searchbox", { name: "Session documents" })).toBeInTheDocument();

    fireEvent.click(documents);
    expect(directory).toHaveAttribute("aria-expanded", "true");
    expect(documents).toHaveAttribute("aria-expanded", "true");
  });

  it("keeps directory search and glob filters when layers collapse and reopen", () => {
    renderPanel({
      conversationId: "conv_layout_filters",
      files: [file("docs/Guide.md")],
      workingDir: "/opt/work/proj",
    });

    fireEvent.change(screen.getByRole("searchbox", { name: "Search all files" }), {
      target: { value: "Guide" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Show search filters" }));
    fireEvent.change(screen.getByRole("textbox", { name: "files to include" }), {
      target: { value: "*.md" },
    });

    fireEvent.click(screen.getByRole("button", { name: /Session documents/ }));
    expect(screen.queryByRole("searchbox", { name: "Search all files" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Directory" }));

    expect(screen.getByRole("searchbox", { name: "Search all files" })).toHaveValue("Guide");
    expect(screen.getByRole("textbox", { name: "files to include" })).toHaveValue("*.md");
  });

  it("reveals the directory layer when a folder is revealed while documents are focused", () => {
    renderPanel({
      conversationId: "conv_layout_reveal",
      files: [],
      workingDir: "/opt/work/proj",
    });

    fireEvent.click(screen.getByRole("button", { name: /Session documents/ }));
    expect(screen.getByRole("button", { name: "Directory" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );

    act(() => revealFolderInFilesPanel("conv_layout_reveal", "/opt/work/proj/docs"));
    expect(screen.getByRole("button", { name: "Directory" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(screen.getByRole("searchbox", { name: "Search all files" })).toBeInTheDocument();
  });

  it("reveals the directory layer when a folder path is typed while documents are focused", async () => {
    renderPanel({
      conversationId: "conv_layout_typed",
      files: [],
      workingDir: "/opt/work/proj",
      reachable: {
        unconfined: true,
        roots: [{ path: "/opt/work/proj", access: "write", origin: "cwd" }],
      },
    });
    fetchAllFilesMock.mockResolvedValue({ available: true, data: [dir("src")], truncated: false });
    fireEvent.click(screen.getByRole("button", { name: /Session documents/ }));
    expect(screen.getByRole("button", { name: "Directory" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );

    fireEvent.click(screen.getByTestId("browse-location-path"));
    const input = screen.getByRole("textbox", { name: "File or folder path" });
    fireEvent.change(input, { target: { value: "src" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Directory" })).toHaveAttribute(
        "aria-expanded",
        "true",
      ),
    );
  });

  it("refreshes documents with the header refresh action", async () => {
    const refresh = vi.fn();
    useSessionDocumentsMock.mockReturnValue({
      ...emptyDocumentsResult(),
      refresh,
    });
    renderPanel({
      conversationId: "conv_layout_refresh",
      files: [],
      workingDir: "/opt/work/proj",
    });

    fireEvent.click(screen.getByRole("button", { name: "Refresh files" }));
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
  });

  it("loads history on the first visible open and refreshes it when the mounted tree reopens", () => {
    const refreshLatest = vi.fn();
    useSessionDocumentsMock.mockReturnValue({ ...emptyDocumentsResult(), refreshLatest });
    const view = renderPanel({ conversationId: "conv_visibility", files: [], visible: false });
    expect(useSessionDocumentsMock).toHaveBeenLastCalledWith(undefined);

    view.rerender(panelAt("conv_visibility", { visible: true }));
    expect(useSessionDocumentsMock).toHaveBeenLastCalledWith("conv_visibility");
    expect(refreshLatest).not.toHaveBeenCalled();

    view.rerender(panelAt("conv_visibility", { visible: false }));
    expect(refreshLatest).not.toHaveBeenCalled();
    view.rerender(panelAt("conv_visibility", { visible: true }));
    expect(refreshLatest).toHaveBeenCalledTimes(1);
  });

  it("keeps document controls and the hook out of the Changed view", () => {
    renderPanel({
      conversationId: "conv_layout_changes",
      flatView: true,
      files: [],
      changedFiles: [changedFile("src/App.tsx")],
    });

    expect(useSessionDocumentsMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Directory" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Session documents/ })).toBeNull();
  });

  it("lets the classic files panel switch to a server shared folder and return via Back", async () => {
    vi.mocked(useServerFolders).mockReturnValue({
      data: [
        {
          id: "sf_shared",
          object: "server_folder",
          alias: "Shared Docs",
          abilities: { read: true, write: false, delete: false, manage: false },
          host_access: "read",
          other_hosts: "none",
          revision: 1,
        },
      ],
    } as never);

    renderPanel({
      conversationId: "conv_classic_server",
      workingDir: "/opt/work/project",
      files: [
        { path: "README.md", name: "README.md", type: "file", bytes: 12, modified_at: 1700000000 },
      ],
    });

    fireEvent.click(screen.getByTestId("files-location-dropdown-trigger"));
    const menu = await screen.findByTestId("files-location-dropdown-content");
    fireEvent.click(menu.querySelector('[data-testid="server-folder-row-sf_shared"] button')!);

    expect(screen.getByTestId("browse-location-path")).toHaveTextContent("server:sf_shared");
    const backBtn = screen.getByRole("button", { name: "Back to working folder" });
    fireEvent.click(backBtn);
    expect(screen.getByTestId("browse-location-path")).toHaveTextContent("/opt/work/project");
  });

  it("still exposes server shared folders in the classic dropdown when workspaceRoot is null", async () => {
    vi.mocked(useServerFolders).mockReturnValue({
      data: [
        {
          id: "sf_shared",
          object: "server_folder",
          alias: "Shared Docs",
          abilities: { read: true, write: false, delete: false, manage: false },
          host_access: "read",
          other_hosts: "none",
          revision: 1,
        },
      ],
    } as never);

    renderPanel({
      conversationId: "conv_classic_null_root",
      workingDir: null,
      files: [],
    });

    fireEvent.click(screen.getByTestId("files-location-dropdown-trigger"));
    const menu = await screen.findByTestId("files-location-dropdown-content");
    fireEvent.click(menu.querySelector('[data-testid="server-folder-row-sf_shared"] button')!);

    expect(useAllFilesMock).toHaveBeenLastCalledWith(
      "conv_classic_null_root",
      { enabled: true },
      "server:sf_shared",
    );
  });
});
