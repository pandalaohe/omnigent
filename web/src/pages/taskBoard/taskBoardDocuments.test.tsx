import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { PropsWithChildren } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as Identity from "@/lib/identity";
import type * as Toast from "sonner";
import type { CodeViewerProps } from "@/shell/CodeViewer";
import type { BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import { boardDefaults, BOARD_PREFERENCES_KEY, useBoardPreferences } from "./taskBoardPreferences";
import {
  DOC_VIEW_MAX_BYTES,
  docTimeSinceIso,
  matchesDocSuffix,
  pickLiveSessionForHost,
  splitDocKey,
  type DocFileEntry,
} from "./taskBoardDocumentsData";
import { TaskBoardDocuments } from "./TaskBoardDocuments";
import { TaskBoardDocumentsViewer } from "./TaskBoardDocumentsViewer";
import { TaskBoardOverview } from "./TaskBoardOverview";
import { TaskBoardDetail } from "./TaskBoardDetail";
import { TaskBoardSessionDetail } from "./TaskBoardSessions";
import { useBoardSidePanel } from "./SidePanel";
import { mergeOverviewWithSessions, type OverviewResponse } from "./taskBoardOverviewData";

const { mockFetch, mockToastSuccess, mockToastError, mockToastInfo } = vi.hoisted(() => ({
  mockFetch: vi.fn(),
  mockToastSuccess: vi.fn(),
  mockToastError: vi.fn(),
  mockToastInfo: vi.fn(),
}));

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof Identity>()),
  authenticatedFetch: mockFetch,
  getCurrentUserId: () => "user-1",
}));

vi.mock("sonner", async (importOriginal) => ({
  ...(await importOriginal<typeof Toast>()),
  toast: Object.assign(vi.fn(), {
    success: mockToastSuccess,
    error: mockToastError,
    info: mockToastInfo,
    dismiss: vi.fn(),
  }),
}));

vi.mock("@/shell/CodeViewer", () => ({
  CodeViewer: ({ path, conversationId, viewMode, fileQuery, binaryQuery }: CodeViewerProps) => (
    <div
      data-testid="mock-code-viewer"
      data-path={path}
      data-session={conversationId}
      data-mode={viewMode}
      data-content={fileQuery?.data?.content ?? ""}
      data-binary={binaryQuery?.data ? "yes" : "no"}
    >
      {fileQuery?.data?.content ?? path}
    </div>
  ),
}));

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeWrapper(initialEntry = "/task-board#tab=documents") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }: PropsWithChildren) => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>{children}</MemoryRouter>
    </QueryClientProvider>
  );
  return { client, Wrapper };
}

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  localStorage.clear();
});

describe("S18b documents data helpers", () => {
  it("matches suffixes identically to the server rules", () => {
    expect(matchesDocSuffix("prototype-r6.html", "html", "html")).toBe(true);
    expect(matchesDocSuffix("prototype-r6.html", "html", ".html")).toBe(true);
    expect(matchesDocSuffix("notes_design.md", "md", "_design.md")).toBe(true);
    expect(matchesDocSuffix("notes_design.md", "md", "html _design.md")).toBe(true);
    expect(matchesDocSuffix("notes_design.md", "md", "html, _other.md")).toBe(false);
    expect(matchesDocSuffix("shot-1.png", "png", "shot-?.png")).toBe(true);
    expect(matchesDocSuffix("shot-10.png", "png", "shot-?.png")).toBe(false);
    expect(matchesDocSuffix("board-r6-final.html", "html", "*r6*.html")).toBe(true);
    expect(matchesDocSuffix("anything.txt", "txt", "   ")).toBe(true);
  });

  it("splits keys into prefix and trailing number and formats since timestamps", () => {
    expect(splitDocKey("DOCS-027")).toEqual(["DOCS-", "027"]);
    expect(splitDocKey("DOCS-010b")).toEqual(["DOCS-", "010b"]);
    expect(splitDocKey(null)).toBeNull();
    expect(docTimeSinceIso("all")).toBeUndefined();
    expect(typeof docTimeSinceIso("today")).toBe("string");
    expect(typeof docTimeSinceIso("7d")).toBe("string");
  });

  it("picks linked live session on the file's host, else most recent live session on that host", () => {
    const hosts = [
      { host_id: "host-a-id", name: "workstation-a" },
      { host_id: "host-b-id", name: "workstation-b" },
    ];
    const sessions: BoardSession[] = [
      {
        id: "s-arch",
        host_id: "host-a-id",
        status: "idle",
        archived: true,
        updated_at: 500,
      },
      {
        id: "s-offline",
        host_id: "host-a-id",
        status: "idle",
        host_online: false,
        updated_at: 450,
      },
      {
        id: "s-old-a",
        host_id: "host-a-id",
        status: "idle",
        host_online: true,
        runner_online: true,
        updated_at: 100,
      },
      {
        id: "s-new-a",
        host_id: "host-a-id",
        status: "running",
        host_online: true,
        runner_online: true,
        updated_at: 300,
      },
      {
        id: "s-b",
        host_id: "host-b-id",
        status: "running",
        host_online: true,
        runner_online: true,
        updated_at: 400,
      },
    ];

    expect(pickLiveSessionForHost(sessions, "workstation-a", ["s-old-a"], hosts).session?.id).toBe(
      "s-old-a",
    );
    expect(pickLiveSessionForHost(sessions, "workstation-a", ["s-b"], hosts).session?.id).toBe(
      "s-new-a",
    );
    expect(pickLiveSessionForHost(sessions, "workstation-c", [], hosts).session).toBeNull();

    // Matches case-insensitively, by hostAliases, by explicit hostId, and by workedBy host alias.
    expect(pickLiveSessionForHost(sessions, "WORKSTATION-A", [], hosts).session?.id).toBe(
      "s-new-a",
    );
    expect(
      pickLiveSessionForHost(sessions, "WSA", [], hosts, {
        hostAliases: { "host-a-id": "WSA" },
      }).session?.id,
    ).toBe("s-new-a");
    expect(
      pickLiveSessionForHost(
        [
          {
            id: "s-custom",
            host_id: "host-a-id",
            status: "running",
            hostObservation: { hostId: "host-a-id", hostOnline: true, runnerOnline: true },
            updated_at: 400,
          },
          {
            id: "s-runner-down",
            host_id: "host-a-id",
            status: "running",
            hostObservation: { hostId: "host-a-id", hostOnline: true, runnerOnline: false },
            updated_at: 600,
          },
        ],
        "WSA",
        [],
        [{ host_id: "host-a-id", name: "Workstation Pro" }],
        {
          workedBy: [{ session: "s-custom", host: "WSA" }],
        },
      ),
    ).toEqual({
      session: expect.objectContaining({ id: "s-custom" }),
      hostId: "host-a-id",
    });
    expect(pickLiveSessionForHost(sessions, "WSA", [], hosts, { hostId: "host-a-id" }).hostId).toBe(
      "host-a-id",
    );
    expect(
      pickLiveSessionForHost(
        sessions,
        "workstation-a",
        [],
        [{ host_id: "host-a-id", name: "workstation-a", state: "offline" }],
      ).session,
    ).toBeNull();
  });

  it("persists docFilters in board preferences and rejects malformed entries", () => {
    localStorage.setItem(
      BOARD_PREFERENCES_KEY,
      JSON.stringify({
        docFilters: [
          {
            id: "f1",
            name: "Design HTML",
            q: "design",
            suffix: ".html",
            kind: "html",
            time: "7d",
          },
          { id: "", name: "Bad", kind: "html", time: "7d" },
        ],
      }),
    );
    const { result } = renderHook(() => useBoardPreferences());
    expect(result.current[0].docFilters).toEqual([
      { id: "f1", name: "Design HTML", q: "design", suffix: ".html", kind: "html", time: "7d" },
    ]);
  });
});

describe("S18b TaskBoardDocuments", () => {
  const sampleFiles: DocFileEntry[] = [
    {
      id: "file-1",
      source_id: "feed",
      uid: "u1",
      project_key: "proj-1",
      group_id: "TKB",
      host: "workstation-a",
      name: "prototype-r6.html",
      path: "/opt/work/project/docs/prototype-r6.html",
      ext: "html",
      kind: "html",
      size: 12000,
      modified: "2026-12-10T10:00:00Z",
      old: false,
      version: null,
    },
    {
      id: "file-2",
      source_id: "feed",
      uid: "u1",
      project_key: "proj-1",
      group_id: "TKB",
      host: "workstation-a",
      name: "design-r6.md",
      path: "/opt/work/project/docs/design-r6.md",
      ext: "md",
      kind: "md",
      size: 4200,
      modified: "2026-12-10T09:00:00Z",
      old: false,
      version: null,
    },
    {
      id: "file-big",
      source_id: "feed",
      uid: "u2",
      project_key: "proj-1",
      group_id: "",
      host: "workstation-none",
      name: "huge-bundle.html",
      path: "/opt/work/project/docs/huge-bundle.html",
      ext: "html",
      kind: "html",
      size: DOC_VIEW_MAX_BYTES + 1024,
      modified: "2026-12-10T08:00:00Z",
      old: false,
      version: null,
    },
  ];

  function installDocApiMocks(requests: string[], { paged = false, stalePage = false } = {}) {
    let rejectContinuation = stalePage;
    mockFetch.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      requests.push(`${url.pathname}${url.search}`);
      if (url.pathname === "/v1/me/tasks/files/tree") {
        const project = url.searchParams.get("project");
        if (!project) {
          return jsonResponse({
            total: 3,
            projects: [
              {
                project: "proj-1",
                name: "Omnigent",
                hosts: [{ host: "workstation-a", n: 2 }],
                n: 3,
                last: "2026-12-10T10:00:00Z",
              },
            ],
          });
        }
        return jsonResponse({
          project: "proj-1",
          name: "Omnigent",
          series: [
            {
              group: "TKB",
              name: "Task board",
              tasks: 1,
              files: 2,
              active: true,
              last: "2026-12-10T10:00:00Z",
            },
            {
              group: "OLD",
              name: "Finished series",
              tasks: 1,
              files: 1,
              active: false,
              last: "2026-12-08T10:00:00Z",
            },
            {
              group: "",
              name: null,
              tasks: 1,
              files: 1,
              active: true,
              last: "2026-12-10T08:00:00Z",
            },
          ],
        });
      }
      if (url.pathname === "/v1/me/tasks/files/tasks") {
        const closed = url.searchParams.get("closed") === "true";
        const group = url.searchParams.get("group");
        const cursor = url.searchParams.get("cursor");
        if (cursor && rejectContinuation) {
          rejectContinuation = false;
          return jsonResponse({ error: { code: "stale_cursor" } }, 409);
        }
        if (closed) {
          return jsonResponse({
            tasks: [
              {
                source_id: "feed",
                uid: "u-closed",
                key: "TKB-001",
                title: "Closed task",
                project_key: "proj-1",
                group_id: "TKB",
                closed: true,
                archived: true,
                n: 1,
                last: "2026-12-07T10:00:00Z",
              },
            ],
            next_cursor: null,
            capped: false,
            matched: { tasks: 2, files: 3 },
            closed_matched: { tasks: 1, files: 1 },
            scope_files: 4,
          });
        }
        const openTasks =
          group === ""
            ? [
                {
                  source_id: "feed",
                  uid: "u2",
                  key: null,
                  title: "No series task",
                  project_key: "proj-1",
                  group_id: "",
                  closed: false,
                  archived: false,
                  n: 1,
                  last: "2026-12-10T08:00:00Z",
                },
              ]
            : [
                {
                  source_id: "feed",
                  uid: "u1",
                  key: "TKB-027",
                  title: "Documents web",
                  project_key: "proj-1",
                  group_id: "TKB",
                  closed: false,
                  archived: false,
                  n: 2,
                  last: "2026-12-10T10:00:00Z",
                },
                {
                  source_id: "feed",
                  uid: "u2",
                  key: null,
                  title: "No series task",
                  project_key: "proj-1",
                  group_id: "",
                  closed: false,
                  archived: false,
                  n: 1,
                  last: "2026-12-10T08:00:00Z",
                },
              ];
        return jsonResponse({
          tasks: paged ? openTasks.slice(cursor ? 1 : 0, cursor ? 2 : 1) : openTasks,
          next_cursor: paged && !cursor ? "page-2" : null,
          capped: url.searchParams.get("q") === "capped",
          matched: { tasks: openTasks.length, files: openTasks.length + 1 },
          closed_matched: { tasks: 1, files: 1 },
          scope_files: 4,
        });
      }
      if (url.pathname === "/v1/me/tasks/files") {
        const uid = url.searchParams.get("uid");
        if (uid === "u-closed") {
          return jsonResponse({
            files: [
              { ...sampleFiles[1], id: "file-closed", uid: "u-closed", name: "closed-note.md" },
            ],
            capped: false,
          });
        }
        return jsonResponse({
          files: sampleFiles.filter((f) => f.uid === uid),
          capped: false,
        });
      }
      if (url.pathname === "/v1/me/tasks/item") {
        return jsonResponse({
          uid: "u1",
          title: "Documents web",
          "omnigent.ai:source": "feed",
          "omnigent.ai:key": "TKB-027",
          "omnigent.ai:workedBy": [
            { session: "s-a", from: "2026-12-10T09:00:00Z", host: "workstation-a" },
          ],
        });
      }
      if (url.pathname.includes("/filesystem/")) {
        return new Response("# Design R6", { headers: { "Content-Type": "text/markdown" } });
      }
      return jsonResponse({});
    });
  }

  it("renders project -> series tree, task accordion (one open across both folds), and viewer", async () => {
    const requests: string[] = [];
    installDocApiMocks(requests);
    const { Wrapper } = makeWrapper();
    const updatePreferences = vi.fn(() => true);

    render(
      <TaskBoardDocuments
        sessions={[
          {
            id: "s-a",
            host_id: "h-a",
            title: "Docs session",
            status: "running",
            host_online: true,
            runner_online: true,
            updated_at: 100,
          },
        ]}
        hosts={[
          {
            host_id: "h-a",
            name: "workstation-a",
            owner: null,
            state: "online",
            since: null,
            last_snapshot: null,
            last_runner_count: 1,
          },
        ]}
        preferences={boardDefaults}
        updatePreferences={updatePreferences}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
      { wrapper: Wrapper },
    );

    // Left tree loads projects (no file/task rows inside tree)
    expect(await screen.findByText("Omnigent")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Omnigent/ }));
    expect(await screen.findByText("TKB")).toBeInTheDocument();
    expect(screen.getByText(/Series finished/i)).toBeInTheDocument();
    expect(screen.getByText(/Tasks without a series/i)).toBeInTheDocument();

    // Open first task row, then second task row -> only second stays open
    const firstTaskBtn = await screen.findByRole("button", { name: /Documents web/ });
    fireEvent.click(firstTaskBtn);
    expect(await screen.findByText("design-r6.md")).toBeInTheDocument();

    const secondTaskBtn = screen.getByRole("button", { name: /No series task/ });
    fireEvent.click(secondTaskBtn);
    await waitFor(() => {
      expect(screen.queryByText("design-r6.md")).not.toBeInTheDocument();
    });
    expect(await screen.findByText("huge-bundle.html")).toBeInTheDocument();

    // Clicking first task again opens it and clicking design-r6.md opens CodeViewer without prefetch
    fireEvent.click(firstTaskBtn);
    const mdRow = await screen.findByText("design-r6.md");
    fireEvent.click(mdRow);
    const viewer = await screen.findByTestId("mock-code-viewer");
    expect(viewer).toHaveAttribute("data-path", "/opt/work/project/docs/design-r6.md");
    expect(viewer).toHaveAttribute("data-session", "s-a");

    // Closing task fold opens and keeps single-open accordion across both folds
    const closedFoldSummary = screen.getByText(/Ended tasks/i);
    fireEvent.click(closedFoldSummary);
    const closedTaskBtn = await screen.findByRole("button", { name: /Closed task/ });
    fireEvent.click(closedTaskBtn);
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /design-r6\.md/ })).not.toBeInTheDocument();
    });
    expect(await screen.findByText("closed-note.md")).toBeInTheDocument();
  });

  it("debounces name/suffix filters by 140 ms and shows bounded-search notice when capped", async () => {
    vi.useFakeTimers();
    const requests: string[] = [];
    installDocApiMocks(requests);
    const { Wrapper } = makeWrapper();

    render(
      <TaskBoardDocuments
        sessions={[]}
        hosts={[]}
        preferences={boardDefaults}
        updatePreferences={vi.fn(() => true)}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
      { wrapper: Wrapper },
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    const beforeCount = requests.filter((r) => r.includes("/tasks/files/tasks")).length;

    const searchInput = screen.getByRole("searchbox");
    fireEvent.change(searchInput, { target: { value: "capped" } });
    expect(requests.filter((r) => r.includes("q=capped")).length).toBe(0);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(requests.filter((r) => r.includes("q=capped")).length).toBeGreaterThanOrEqual(1);
    expect(requests.filter((r) => r.includes("/tasks/files/tasks")).length).toBeGreaterThan(
      beforeCount,
    );
    await vi.waitFor(() => expect(screen.getByText(/2,000|2000/)).toBeInTheDocument());
  });

  it("restarts an expired continuation and pins the time window across pages and task files", async () => {
    const requests: string[] = [];
    installDocApiMocks(requests, { paged: true, stalePage: true });
    const { Wrapper } = makeWrapper();
    render(
      <TaskBoardDocuments
        sessions={[]}
        hosts={[]}
        preferences={boardDefaults}
        updatePreferences={vi.fn(() => true)}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
      { wrapper: Wrapper },
    );

    const more = () => screen.findByRole("button", { name: "Show 50 more" });
    fireEvent.click(await more());
    expect(await screen.findByRole("alert")).toHaveTextContent("Retry from the first page");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    fireEvent.click(await more());
    expect(await screen.findByRole("button", { name: /No series task/ })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: /Documents web/ }));
    expect(await screen.findByText("design-r6.md")).toBeVisible();

    const query = (url: string) => new URL(url, "http://localhost").searchParams;
    const first = requests.find((url) => url.includes("/files/tasks?"));
    expect(first).toBeDefined();
    const since = query(first!).get("since");
    expect(since).toBeTruthy();
    expect(
      requests.filter((path) => path.includes("/files/tasks?") && !query(path).has("cursor")),
    ).toHaveLength(2);
    for (const url of requests.filter(
      (path) => path.includes("/files/tasks?") || path.includes("/files?"),
    )) {
      expect(query(url).get("since")).toBe(since);
    }
  });

  it("waits for the task session before loading a relative preview and keys by the selected workspace", async () => {
    let resolveTask!: (response: Response) => void;
    const firstTask = new Promise<Response>((resolve) => {
      resolveTask = resolve;
    });
    const requestedSessions: string[] = [];
    mockFetch.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/v1/me/tasks/item") {
        const uid = url.searchParams.get("uid");
        if (uid === "u1") return firstTask;
        return jsonResponse(uid === "u2" ? { "omnigent.ai:workedBy": [{ session: "s-new" }] } : {});
      }
      const [, session] = /^\/v1\/sessions\/([^/]+).*\/filesystem\//.exec(url.pathname) ?? [];
      if (session) {
        requestedSessions.push(session);
        return new Response(session, {
          headers: {
            "Content-Type": "text/markdown",
            "Content-Length": url.pathname.endsWith("large.md")
              ? String(DOC_VIEW_MAX_BYTES + 1)
              : String(session.length),
          },
        });
      }
      return jsonResponse({});
    });
    const { Wrapper } = makeWrapper();
    const file = { ...sampleFiles[1], path: "notes.md", host: "h-a" };
    const view = (entry: DocFileEntry) => (
      <TaskBoardDocumentsViewer
        file={entry}
        sessions={[
          { id: "s-linked", host_id: "h-a", status: "idle", updated_at: 100 },
          { id: "s-new", host_id: "h-a", status: "running", updated_at: 200 },
        ]}
        hosts={[]}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />
    );
    const { rerender } = render(view(file), { wrapper: Wrapper });
    expect(screen.getByText("Loading file content…")).toBeVisible();
    expect(requestedSessions).toEqual([]);
    resolveTask(jsonResponse({ "omnigent.ai:workedBy": [{ session: "s-linked" }] }));
    expect(await screen.findByTestId("mock-code-viewer")).toHaveAttribute(
      "data-content",
      "s-linked",
    );
    rerender(view({ ...file, id: "different-task-file", uid: "u2" }));
    await waitFor(() =>
      expect(screen.getByTestId("mock-code-viewer")).toHaveAttribute("data-content", "s-new"),
    );
    rerender(view({ ...file, id: "unlinked-file", uid: "u3" }));
    expect(await screen.findByText(/No linked live session/)).toBeVisible();
    expect(requestedSessions).toEqual(["s-linked", "s-new"]);
    rerender(view({ ...file, path: "large.md" }));
    expect(await screen.findByText(/exceeds 5 MB viewer cap/)).toBeVisible();
    expect(screen.queryByTestId("mock-code-viewer")).not.toBeInTheDocument();
  });

  it("opens removed HTML from the scoped Git response without asking for a live artifact", async () => {
    const requests: string[] = [];
    mockFetch.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      requests.push(url.pathname);
      return url.pathname === "/v1/hosts/h-a/file-state"
        ? jsonResponse({
            state: "removed",
            version: { commit: "abcdef0", bytes: 35 },
            removed_by: null,
            content: "<!doctype html><h1>Restored view</h1>",
          })
        : jsonResponse({});
    });
    const { Wrapper } = makeWrapper();
    render(
      <TaskBoardDocumentsViewer
        file={{ ...sampleFiles[0], old: true, path: "C:/project/report.html" }}
        sessions={[]}
        hosts={[
          {
            host_id: "h-a",
            name: "workstation-a",
            state: "online",
            owner: null,
            since: null,
            last_snapshot: null,
            last_runner_count: 0,
          },
        ]}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
      { wrapper: Wrapper },
    );
    const frame = await screen.findByTitle("HTML preview from Git");
    expect(frame).toHaveAttribute("sandbox", "");
    expect(frame.getAttribute("srcdoc")).toMatch(/^<!doctype html><html><head><meta /);
    expect(frame.getAttribute("srcdoc")).toContain("<h1>Restored view</h1>");
    expect(requests).toEqual(["/v1/me/tasks/item", "/v1/hosts/h-a/file-state"]);
  });

  it("renders Overview 文档 · 今天 block and Task/Session card 文档 blocks", async () => {
    const task: BoardTask = {
      uid: "u1",
      title: "Documents web",
      "omnigent.ai:source": "feed",
      "omnigent.ai:project": "proj-1",
      "omnigent.ai:group": { id: "TKB", name: "Task board" },
      "omnigent.ai:groupId": "TKB",
    };
    mockFetch.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/v1/me/tasks/item") return jsonResponse(task);
      if (url.pathname === "/v1/me/tasks/by-session") {
        return jsonResponse({ session: "s-a", entries: [task] });
      }
      if (url.pathname === "/v1/sessions/s-a") {
        return jsonResponse({ id: "s-a", status: "running", title: "Docs session" });
      }
      if (url.pathname === "/v1/me/tasks/files") {
        return jsonResponse({
          files: [
            {
              id: "f1",
              source_id: "feed",
              uid: "u1",
              project_key: "proj-1",
              group_id: "TKB",
              host: "workstation-a",
              name: "spec.md",
              path: "/opt/work/project/spec.md",
              ext: "md",
              kind: "md",
              size: 100,
              modified: "2026-12-10T10:00:00Z",
              old: false,
              version: null,
            },
          ],
          capped: false,
        });
      }
      return jsonResponse({});
    });

    const onOpenDocuments = vi.fn();
    const { Wrapper } = makeWrapper("/task-board");
    const overview: OverviewResponse = {
      asOf: "2026-12-10T12:00:00Z",
      project: null,
      tiles: {
        done24: 1,
        done24Projects: 1,
        now: 1,
        otherOpen: 0,
        shelved: 0,
        stalled: 0,
        waitingTasks: 0,
        runningTasks: 0,
      },
      waiting: { decide: [], stalled: [] },
      now: { total: 0, items: [] },
      timeline: {
        pastFrom: "2026-12-09T12:00:00Z",
        now: "2026-12-10T12:00:00Z",
        futureTo: "2026-12-11T00:00:00Z",
        done24Total: 0,
        started24Total: 0,
        done6h: [],
        done2h: [],
        started6h: [],
        started3h: [],
        earlier: { count: 0, items: [] },
        future12h: { count: 0, items: [] },
        later: { count: 0, items: [] },
        unplannedTodo: { count: 0, items: [] },
        sourcesWithoutPlanned: [],
      },
      projects: [],
      docs_today: {
        n: 2,
        by_kind: { html: 1, md: 1, image: 0, pdf: 0, other: 0 },
        rows: [
          {
            id: "f-html",
            source_id: "feed",
            uid: "u1",
            project_key: "proj-1",
            group_id: "TKB",
            host: "workstation-a",
            name: "prototype-r6.html",
            path: "/opt/work/project/prototype-r6.html",
            ext: "html",
            kind: "html",
            size: 2048,
            modified: "2026-12-10T11:00:00Z",
            old: false,
            version: null,
          },
          {
            id: "f-md",
            source_id: "feed",
            uid: "u1",
            project_key: "proj-1",
            group_id: "TKB",
            host: "workstation-a",
            name: "design-r6.md",
            path: "/opt/work/project/design-r6.md",
            ext: "md",
            kind: "md",
            size: 1024,
            modified: "2026-12-10T10:00:00Z",
            old: false,
            version: null,
          },
        ],
      },
    };
    const merged = mergeOverviewWithSessions(overview, [], []);

    render(
      <TaskBoardOverview
        merged={merged}
        hosts={[]}
        accounts={[]}
        preferences={boardDefaults}
        hostsLoading={false}
        hostsFailed={false}
        onRetryHosts={vi.fn()}
        stopped={{
          rows: [],
          history: [],
          count: 0,
          now: Date.now(),
          loading: false,
          failed: false,
          retry: vi.fn(),
          actions: {
            pending: new Set(),
            continueSession: vi.fn(),
            handOver: vi.fn(),
            setArchived: vi.fn(),
            archivePendingId: undefined,
          },
          askPrefixes: [],
          projectNames: new Map([["proj-1", "Omnigent"]]),
          hostNames: new Map(),
          onSelectTask: vi.fn(),
          onSelectSession: vi.fn(),
          onOpenSessions: vi.fn(),
        }}
        movingList={{
          rows: [],
          count: 0,
          loading: false,
          failed: false,
          retry: vi.fn(),
          now: Date.now(),
          projectNames: new Map([["proj-1", "Omnigent"]]),
          hostNames: new Map(),
          onSelectTask: vi.fn(),
          onSelectSession: vi.fn(),
          onOpenSessions: vi.fn(),
        }}
        updatePreferences={vi.fn()}
        onExpandTimeline={vi.fn()}
        onSelectTask={vi.fn()}
        onSelectProject={vi.fn()}
        onOpenDocuments={onOpenDocuments}
      />,
      { wrapper: Wrapper },
    );

    expect(screen.getByText(/Documents · Today/i)).toBeInTheDocument();
    expect(screen.getByText("prototype-r6.html")).toBeInTheDocument();
    expect(screen.getByText("design-r6.md")).toBeInTheDocument();

    // Kind filter chip filters rows in place
    fireEvent.click(screen.getByRole("button", { name: /^HTML\s+1$/i }));
    expect(screen.getByText("prototype-r6.html")).toBeInTheDocument();
    expect(screen.queryByText("design-r6.md")).not.toBeInTheDocument();

    // Task card renders indexed Documents block
    render(
      <TaskBoardDetail
        inSidePanel
        task={task}
        tasks={[task]}
        sessions={[]}
        onSelect={vi.fn()}
        onClose={vi.fn()}
        onOpenDocuments={onOpenDocuments}
      />,
      { wrapper: Wrapper },
    );
    expect(await screen.findByText("spec.md")).toBeInTheDocument();

    // Session card renders Documents block for bound tasks
    function SessionCard() {
      const sidePanel = useBoardSidePanel();
      return (
        <TaskBoardSessionDetail
          sessionId="s-a"
          sessions={[{ id: "s-a", status: "running", title: "Docs session" }]}
          tasks={[task]}
          sidePanel={sidePanel}
          onOpenDocuments={onOpenDocuments}
        />
      );
    }
    render(<SessionCard />, { wrapper: Wrapper });
    await waitFor(() => expect(screen.getAllByText("spec.md")).toHaveLength(2));
  });

  it("omits empty host chips, hides viewer emptyHint, isolates explicit host_id, and preserves linked/POSIX/Windows paths", async () => {
    const requests: string[] = [];
    mockFetch.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      requests.push(url.pathname);
      if (url.pathname === "/v1/me/tasks/files/tree") {
        return jsonResponse({
          total: 5,
          projects: [
            {
              project: "proj-1",
              name: "Omnigent",
              hosts: [
                { host: "", n: 2 },
                { host: "WS-A", n: 3 },
              ],
              n: 5,
              last: "2026-12-10T10:00:00Z",
            },
          ],
        });
      }
      if (url.pathname === "/v1/me/tasks/files/tasks") {
        return jsonResponse({
          tasks: [],
          next_cursor: null,
          capped: false,
          matched: { tasks: 0, files: 0 },
          closed_matched: { tasks: 0, files: 0 },
          scope_files: 5,
        });
      }
      if (url.pathname === "/v1/me/tasks/item") {
        const uid = url.searchParams.get("uid");
        if (uid === "u-worked") {
          return jsonResponse({
            uid: "u-worked",
            "omnigent.ai:workedBy": [{ session: "sess-worked" }],
          });
        }
        return jsonResponse({ uid });
      }
      if (url.pathname === "/v1/hosts/host-alpha/file-state") {
        return jsonResponse({
          state: "present",
          bytes: 38,
          content: "<!doctype html><h1>Back on disk</h1>",
        });
      }
      if (/\/filesystem\//.test(url.pathname)) {
        return new Response("resolved live content", {
          headers: { "Content-Type": "text/markdown", "Content-Length": "21" },
        });
      }
      return jsonResponse({});
    });

    // Explicit host_id is authoritative: another host matching rawLabel must not match.
    const hostBSess: BoardSession = {
      id: "sess-host-b",
      host_id: "host-b",
      status: "running",
      hostObservation: { hostId: "host-b", hostOnline: true, runnerOnline: true },
      updated_at: 600,
    };
    const hostASess: BoardSession = {
      id: "sess-host-a",
      host_id: "host-alpha",
      status: "running",
      hostObservation: { hostId: "host-alpha", hostOnline: true, runnerOnline: true },
      updated_at: 500,
    };
    const conflictHosts = [
      {
        host_id: "host-b",
        name: "workstation-b",
        state: "online" as const,
        owner: null,
        since: null,
        last_snapshot: null,
        last_runner_count: 1,
      },
    ];
    expect(
      pickLiveSessionForHost([hostBSess], "workstation-b", [], conflictHosts, {
        hostId: "host-alpha",
      }),
    ).toEqual({ session: null, hostId: "host-alpha" });
    expect(
      pickLiveSessionForHost([hostBSess, hostASess], "workstation-b", [], conflictHosts, {
        hostId: "host-alpha",
      }),
    ).toEqual({ session: hostASess, hostId: "host-alpha" });

    const { Wrapper } = makeWrapper();
    render(
      <TaskBoardDocuments
        sessions={[]}
        hosts={[]}
        preferences={boardDefaults}
        updatePreferences={vi.fn(() => true)}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
      { wrapper: Wrapper },
    );

    const nav = await screen.findByRole("navigation", { name: "Documents" });
    await waitFor(() => expect(nav.querySelectorAll(".tb-docs-host-chip")).toHaveLength(1));
    expect(nav.querySelector(".tb-docs-host-chip")?.textContent).toBe("WS-A");
    expect(screen.queryByText(/Files load only when clicked/)).not.toBeInTheDocument();

    const onlineHosts = [
      {
        host_id: "host-alpha",
        name: "Workstation Pro",
        state: "online" as const,
        owner: null,
        since: null,
        last_snapshot: null,
        last_runner_count: 1,
      },
    ];

    // 1) Linked worked session keeps workspace-relative path (preserving worktree checkouts).
    requests.length = 0;
    const { rerender } = render(
      <TaskBoardDocumentsViewer
        file={{
          id: "f-worked-rel",
          source_id: "feed",
          uid: "u-worked",
          project_key: "proj-1",
          group_id: "TKB",
          host: "WS-A",
          host_id: "host-alpha",
          name: "report.md",
          path: "docs/reports/item-01/report.md",
          host_path: "/opt/work/project/docs/reports/item-01/report.md",
          ext: "md",
          kind: "md",
          size: 21,
          modified: "2026-12-10T10:00:00Z",
          old: false,
          version: null,
        }}
        sessions={[
          {
            id: "sess-worked",
            host_id: "host-alpha",
            status: "running",
            hostObservation: { hostId: "host-alpha", hostOnline: true, runnerOnline: true },
            updated_at: 700,
          },
          hostASess,
        ]}
        hosts={onlineHosts}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
      { wrapper: Wrapper },
    );
    const workedViewer = await screen.findByTestId("mock-code-viewer");
    expect(workedViewer).toHaveAttribute("data-content", "resolved live content");
    expect(workedViewer).toHaveAttribute("data-session", "sess-worked");
    expect(workedViewer).toHaveAttribute("data-path", "docs/reports/item-01/report.md");

    // 2) Unlinked same-host active session uses server-resolved POSIX host_path.
    rerender(
      <TaskBoardDocumentsViewer
        file={{
          id: "f-unlinked-posix",
          source_id: "feed",
          uid: "u-unlinked",
          project_key: "proj-1",
          group_id: "TKB",
          host: "WS-A",
          host_id: "host-alpha",
          name: "report.md",
          path: "docs/reports/item-01/report.md",
          host_path: "/opt/work/project/docs/reports/item-01/report.md",
          ext: "md",
          kind: "md",
          size: 21,
          modified: "2026-12-10T10:00:00Z",
          old: false,
          version: null,
        }}
        sessions={[hostASess]}
        hosts={onlineHosts}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
    );
    await waitFor(() =>
      expect(screen.getByTestId("mock-code-viewer")).toHaveAttribute(
        "data-path",
        "/opt/work/project/docs/reports/item-01/report.md",
      ),
    );

    // 3) Unlinked Windows host_path is not sent to runner preview or host file-state for present files.
    requests.length = 0;
    rerender(
      <TaskBoardDocumentsViewer
        file={{
          id: "f-unlinked-win",
          source_id: "feed",
          uid: "u-win",
          project_key: "proj-1",
          group_id: "TKB",
          host: "WinBox",
          host_id: "host-alpha",
          name: "win.md",
          path: "docs/win.md",
          host_path: String.raw`C:\work\project\docs\win.md`,
          ext: "md",
          kind: "md",
          size: 28,
          modified: "2026-12-10T10:00:00Z",
          old: false,
          version: null,
        }}
        sessions={[hostASess]}
        hosts={onlineHosts}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
    );
    expect(
      await screen.findByText("No linked live session on WinBox for this workspace-relative path."),
    ).toBeVisible();
    expect(screen.getAllByText("WinBox:docs/win.md").length).toBeGreaterThan(0);
    expect(requests.some((p) => p.includes("/file-state") || p.includes("/filesystem/"))).toBe(
      false,
    );

    // 4) Archived HTML present again on online host without live session renders via sandboxed iframe, not /artifacts.
    requests.length = 0;
    rerender(
      <TaskBoardDocumentsViewer
        file={{
          id: "f-archived-present-html",
          source_id: "feed",
          uid: "u-arch-html",
          project_key: "proj-1",
          group_id: "TKB",
          host: "WS-A",
          host_id: "host-alpha",
          name: "restored.html",
          path: "docs/restored.html",
          host_path: "/opt/work/project/docs/restored.html",
          ext: "html",
          kind: "html",
          size: 38,
          modified: "2026-12-10T10:00:00Z",
          old: true,
          version: null,
        }}
        sessions={[]}
        hosts={onlineHosts}
        onOpenTask={vi.fn()}
        onOpenSession={vi.fn()}
        onOpenHistory={vi.fn()}
      />,
    );
    const archivedFrame = await screen.findByTitle("restored.html");
    expect(archivedFrame).toHaveAttribute("sandbox", "");
    expect(archivedFrame.getAttribute("srcdoc")).toContain("<h1>Back on disk</h1>");
    expect(requests.some((p) => p.includes("/artifacts"))).toBe(false);
  });
});
