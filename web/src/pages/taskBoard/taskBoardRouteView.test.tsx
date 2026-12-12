import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { TaskBoardRoutes } from "./TaskBoardRoutes";
import { readBoardFilters, useBoardFilters, writeBoardFilters } from "./BoardFilterBar";
import { taskScopeGroupId } from "./taskBoardTreeModel";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { useBoardPreferences, BOARD_PREFERENCES_KEY } from "./taskBoardPreferences";
import { taskIdentity, type BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import { DAY, HOUR } from "./taskBoardRouteData";

const EMPTY_SESSIONS: BoardSession[] = [];
const NOW = Date.parse("2026-12-09T12:00:00Z");
const NOW_ISO = new Date(NOW).toISOString();

const mocks = vi.hoisted(() => ({
  info: { task_board_enabled: true } as { task_board_enabled: boolean },
  fetch: vi.fn(),
}));

vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => mocks.info }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (...args: unknown[]) => mocks.fetch(...args),
  getCurrentUserId: () => "viewer",
}));

const clients: QueryClient[] = [];

beforeEach(() => {
  localStorage.clear();
  mocks.info = { task_board_enabled: true };
  mocks.fetch.mockReset();
  vi.spyOn(Date, "now").mockReturnValue(NOW);
});

afterEach(() => {
  cleanup();
  clients.forEach((client) => client.clear());
  clients.length = 0;
  vi.restoreAllMocks();
});

function makeTask(uid: string, extra: Partial<BoardTask> = {}): BoardTask {
  return {
    uid,
    title: `Task ${uid}`,
    progress: "in-process",
    updated: new Date(NOW - HOUR).toISOString(),
    "omnigent.ai:source": "feed",
    "omnigent.ai:project": "proj-alpha",
    "omnigent.ai:group": { id: "OMN", name: "Omnigent Core" },
    ...extra,
  };
}

function Harness({
  onSelect = vi.fn(),
  onExpandTimeline = vi.fn(),
  onOpenHistory = vi.fn(),
  sessions = EMPTY_SESSIONS,
}: {
  onSelect?: (task: BoardTask) => void;
  onExpandTimeline?: (projectKey: string | null) => void;
  onOpenHistory?: (projectKey: string, groupId: string) => void;
  sessions?: BoardSession[];
}) {
  const filters = useBoardFilters();
  const [preferences, updatePreferences] = useBoardPreferences();
  const sidePanel = useBoardSidePanel();
  const boardControls = { ...filters, sidePanel, preferences, updatePreferences };
  return (
    <>
      <TaskBoardRoutes
        boardControls={boardControls}
        sessions={sessions}
        onSelect={onSelect}
        onExpandTimeline={onExpandTimeline}
        onOpenHistory={onOpenHistory}
      />
      <SidePanel controller={sidePanel} title="Shared details">
        {null}
      </SidePanel>
    </>
  );
}

function renderTree(props: Parameters<typeof Harness>[0] & { initialPath?: string } = {}) {
  const { initialPath = "/", ...harnessProps } = props;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialPath]}>
        <Harness {...harnessProps} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("TaskBoardRoutes S7 project -> series tree", () => {
  it("renders project -> series accordion without legacy view tabs or tokens in the tree", async () => {
    const alphaTasks: BoardTask[] = [
      makeTask("wait-1", {
        "omnigent.ai:key": "ALP-W1",
        "omnigent.ai:workedBy": [
          { session: "s-stopped", from: new Date(NOW - 2 * HOUR).toISOString() },
        ],
      }),
      ...Array.from({ length: 5 }, (_, i) =>
        makeTask(`doing-${i}`, {
          "omnigent.ai:key": `ALP-D${i}`,
          progress: "in-process",
          updated: new Date(NOW - (i + 1) * HOUR).toISOString(),
        }),
      ),
      ...Array.from({ length: 4 }, (_, i) =>
        makeTask(`future-${i}`, {
          "omnigent.ai:key": `ALP-F${i}`,
          progress: "needs-action",
          updated: new Date(NOW - (i + 1) * HOUR).toISOString(),
        }),
      ),
      makeTask("rest-1", {
        "omnigent.ai:key": "ALP-R1",
        updated: new Date(NOW - 5 * DAY).toISOString(),
      }),
    ];
    const betaTasks: BoardTask[] = [
      makeTask("beta-1", {
        "omnigent.ai:project": "proj-beta",
        "omnigent.ai:group": { id: "API", name: "API Gateway" },
        "omnigent.ai:key": "BET-1",
      }),
    ];

    mocks.fetch.mockImplementation(async (raw: string) => {
      const url = new URL(raw, "https://example.com");
      if (url.pathname === "/v1/me/tasks/follows") {
        return Response.json({ follows: [], notices: [] });
      }
      if (url.pathname === "/v1/me/tasks/tree") {
        const openProj = url.searchParams.get("project");
        return Response.json({
          asOf: NOW_ISO,
          openProject: openProj,
          openGroup: url.searchParams.get("group"),
          projects: [
            {
              key: "proj-alpha",
              name: "Alpha Project",
              open: alphaTasks.length,
              activeOpen: openProj === "proj-alpha" ? alphaTasks.length : null,
              shelved: openProj === "proj-alpha" ? 0 : null,
              now: openProj === "proj-alpha" ? 10 : null,
              wait: openProj === "proj-alpha" ? 0 : null,
              stopped: openProj === "proj-alpha" ? 1 : null,
              run: openProj === "proj-alpha" ? 0 : null,
              nowComputed: openProj === "proj-alpha",
              series: [
                {
                  id: "OMN",
                  name: "Omnigent Core",
                  open: alphaTasks.length,
                  activeOpen: openProj === "proj-alpha" ? alphaTasks.length : null,
                  shelved: openProj === "proj-alpha" ? 0 : null,
                  now: openProj === "proj-alpha" ? 10 : null,
                  wait: openProj === "proj-alpha" ? 0 : null,
                  stopped: openProj === "proj-alpha" ? 1 : null,
                  run: openProj === "proj-alpha" ? 0 : null,
                },
              ],
            },
            {
              key: "proj-beta",
              name: "Beta Project",
              open: 1,
              activeOpen: openProj === "proj-beta" ? 1 : null,
              shelved: openProj === "proj-beta" ? 0 : null,
              now: openProj === "proj-beta" ? 1 : null,
              wait: openProj === "proj-beta" ? 0 : null,
              run: openProj === "proj-beta" ? 0 : null,
              nowComputed: openProj === "proj-beta",
              series: [
                {
                  id: "API",
                  name: "API Gateway",
                  open: 1,
                  activeOpen: openProj === "proj-beta" ? 1 : null,
                  shelved: openProj === "proj-beta" ? 0 : null,
                  now: openProj === "proj-beta" ? 1 : null,
                  wait: openProj === "proj-beta" ? 0 : null,
                  run: openProj === "proj-beta" ? 0 : null,
                },
              ],
            },
          ],
          seriesDone: null,
        });
      }
      if (url.pathname === "/v1/me/tasks") {
        const proj = url.searchParams.get("project");
        return Response.json({
          entries: proj === "proj-beta" ? betaTasks : alphaTasks,
          updated: NOW_ISO,
        });
      }
      throw new Error(`Unexpected fetch: ${raw}`);
    });

    renderTree({
      sessions: [
        {
          id: "s-stopped",
          status: "idle",
          liveness: "stopped",
          host_online: true,
          runner_online: true,
        } as BoardSession,
      ],
    });

    const nav = await screen.findByRole("navigation", { name: "Projects and series" });
    // Legacy view tabs (By group / By host / By project / By time) are removed.
    expect(screen.queryByRole("radio", { name: "By group" })).toBeNull();
    expect(screen.queryByRole("radio", { name: "By host" })).toBeNull();
    expect(screen.queryByRole("radio", { name: "By time" })).toBeNull();

    // Accordion opens Alpha by default; series appears, individual task keys do NOT appear in tree.
    expect(await within(nav).findByRole("button", { name: /Omnigent Core/ })).toBeTruthy();
    expect(within(nav).queryByText("ALP-D0")).toBeNull();
    expect(within(nav).queryByRole("button", { name: /API Gateway/ })).toBeNull();

    // Right pane caps doing at 4 (+1 more) and future at 3 (+1 more) and shows "Other 1".
    const pane = screen.getByRole("region", { name: "Alpha Project" });
    expect(await within(pane).findByText("Stopped sessions")).toBeTruthy();
    expect(within(pane).getByText("Other 1")).toBeTruthy();
    expect(within(pane).getAllByText("1 more")).toHaveLength(2);
    expect(within(pane).queryByText("Task doing-4")).toBeNull();
    expect(within(pane).queryByText("Task future-3")).toBeNull();

    // Clicking Beta opens Beta and collapses Alpha (accordion).
    fireEvent.click(within(nav).getByRole("button", { name: /Beta Project/ }));
    expect(await within(nav).findByRole("button", { name: /API Gateway/ })).toBeTruthy();
    expect(within(nav).queryByRole("button", { name: /Omnigent Core/ })).toBeNull();

    // Density toggle switches to compact and persists preference.
    fireEvent.click(screen.getByRole("radio", { name: "Compact" }));
    expect(document.querySelector(".tb-tree.compact")).toBeTruthy();
    expect(JSON.parse(localStorage.getItem(BOARD_PREFERENCES_KEY) ?? "{}").routeRows).toBe(
      "compact",
    );
  });

  it("handles OMN-size 470 done series: 10 recent + 18 keyset pages of 10 + history hand-off", async () => {
    const onOpenHistory = vi.fn();
    const recent10 = Array.from({ length: 10 }, (_, i) =>
      makeTask(`done-7d-${i}`, {
        progress: "completed",
        "omnigent.ai:key": `OMN-D${i}`,
        progressUpdated: new Date(NOW - (i + 1) * HOUR).toISOString(),
      }),
    );
    const page1 = Array.from({ length: 10 }, (_, i) =>
      makeTask(`done-p1-${i}`, {
        progress: "completed",
        "omnigent.ai:key": `OMN-P1-${i}`,
        progressUpdated: new Date(NOW - (20 + i) * HOUR).toISOString(),
      }),
    );
    const page2 = Array.from({ length: 10 }, (_, i) =>
      makeTask(`done-p2-${i}`, {
        progress: "completed",
        "omnigent.ai:key": `OMN-P2-${i}`,
        progressUpdated: new Date(NOW - (40 + i) * HOUR).toISOString(),
      }),
    );

    const closedCalls: string[] = [];
    mocks.fetch.mockImplementation(async (raw: string) => {
      const url = new URL(raw, "https://example.com");
      if (url.pathname === "/v1/me/tasks/follows") {
        return Response.json({ follows: [], notices: [] });
      }
      if (url.pathname === "/v1/me/tasks/tree") {
        return Response.json({
          asOf: NOW_ISO,
          openProject: "proj-alpha",
          openGroup: "OMN",
          projects: [
            {
              key: "proj-alpha",
              name: "Omnigent",
              open: 1,
              activeOpen: 1,
              shelved: 0,
              now: 1,
              wait: 0,
              run: 0,
              nowComputed: true,
              series: [
                {
                  id: "OMN",
                  name: "Omnigent Core",
                  open: 1,
                  activeOpen: 1,
                  shelved: 0,
                  now: 1,
                  wait: 0,
                  run: 0,
                },
              ],
            },
          ],
          seriesDone: { within7d: 28, within30d: 186, hasOlder: true },
        });
      }
      if (url.pathname === "/v1/me/tasks") {
        if (url.searchParams.get("state") === "closed") {
          closedCalls.push(raw);
          const cursor = url.searchParams.get("cursor");
          if (!cursor) {
            return Response.json({
              entries: recent10,
              "omnigent.ai:cursor": "cur-p1",
              updated: NOW_ISO,
            });
          }
          if (cursor === "cur-p1") {
            return Response.json({
              entries: page1,
              "omnigent.ai:cursor": "cur-p2",
              updated: NOW_ISO,
            });
          }
          return Response.json({ entries: page2, updated: NOW_ISO });
        }
        return Response.json({ entries: [makeTask("open-1")], updated: NOW_ISO });
      }
      throw new Error(`Unexpected fetch: ${raw}`);
    });

    renderTree({ initialPath: "/?project=proj-alpha&group=OMN", onOpenHistory });

    // Top 10 recent 7d rows shown directly; earlier 30d fold is lazy (not fetched yet).
    expect(await screen.findByText("Task done-7d-0")).toBeTruthy();
    expect(screen.getByText("Task done-7d-9")).toBeTruthy();
    expect(closedCalls).toHaveLength(1);

    const foldSummary = screen.getByText("Earlier · 176 more within 30 days (10 per page)");
    fireEvent.click(foldSummary);

    // Opening fold fetches page 1 of 18 (1 keyset read of 10).
    expect(await screen.findByText("Task done-p1-0")).toBeTruthy();
    expect(screen.getByText("Page 1 / 18")).toBeTruthy();
    expect(closedCalls).toHaveLength(2);

    // Next fetches page 2 of 18.
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Task done-p2-0")).toBeTruthy();
    expect(screen.getByText("Page 2 / 18")).toBeTruthy();
    expect(closedCalls).toHaveLength(3);

    // Previous returns to cached page 1 with zero extra fetch.
    fireEvent.click(screen.getByRole("button", { name: "Previous" }));
    expect(await screen.findByText("Task done-p1-0")).toBeTruthy();
    expect(closedCalls).toHaveLength(3);

    // Older > 30 days hands off to History with project + series prefilled.
    fireEvent.click(screen.getByRole("button", { name: /More in History/ }));
    expect(onOpenHistory).toHaveBeenCalledWith("proj-alpha", "OMN");
  });

  it("retries the failed done page cursor and preserves page on background tree refresh", async () => {
    const recent10 = Array.from({ length: 10 }, (_, i) =>
      makeTask(`r-${i}`, {
        progress: "completed",
        // Put the 10th recent item 10 minutes inside the 7-day boundary so a +30m asOf refresh
        // crosses its 7-day cutoff without resetting the anchored done pager.
        progressUpdated: new Date(
          i === 9
            ? Date.parse(NOW_ISO) - (7 * 24 * 60 - 10) * 60_000
            : Date.parse(NOW_ISO) - (i + 1) * 3600_000,
        ).toISOString(),
      }),
    );
    const page1 = Array.from({ length: 10 }, (_, i) =>
      makeTask(`p1-${i}`, {
        progress: "completed",
        progressUpdated: new Date(Date.parse(NOW_ISO) - (8 * 24 + i) * 3600_000).toISOString(),
      }),
    );
    const page2 = Array.from({ length: 10 }, (_, i) =>
      makeTask(`p2-${i}`, {
        progress: "completed",
        progressUpdated: new Date(Date.parse(NOW_ISO) - (12 * 24 + i) * 3600_000).toISOString(),
      }),
    );

    let failPage2Once = true;
    let currentAsOf = NOW_ISO;
    const cursorsRequested: (string | null)[] = [];
    vi.spyOn(Date, "now").mockReturnValue(NOW);
    mocks.fetch.mockImplementation(async (raw: string) => {
      const url = new URL(raw, "https://example.com");
      if (url.pathname === "/v1/me/tasks/follows") {
        return Response.json({ follows: [], notices: [] });
      }
      if (url.pathname === "/v1/me/tasks/tree") {
        return Response.json({
          asOf: currentAsOf,
          openProject: "proj-retry",
          openGroup: "OMN-R",
          projects: [
            {
              key: "proj-retry",
              name: "Retry Project",
              open: 1,
              activeOpen: 1,
              shelved: 0,
              now: 1,
              wait: 0,
              run: 0,
              nowComputed: true,
              series: [
                {
                  id: "OMN-R",
                  name: "Retry Core",
                  open: 1,
                  activeOpen: 1,
                  shelved: 0,
                  now: 1,
                  wait: 0,
                  run: 0,
                },
              ],
            },
          ],
          seriesDone: { within7d: 28, within30d: 186, hasOlder: true },
        });
      }
      if (url.pathname === "/v1/me/tasks") {
        if (url.searchParams.get("state") === "closed") {
          const cursor = url.searchParams.get("cursor");
          cursorsRequested.push(cursor);
          if (!cursor) {
            return Response.json({
              entries: recent10,
              "omnigent.ai:cursor": "cur-p1",
              updated: currentAsOf,
            });
          }
          if (cursor === "cur-p1") {
            return Response.json({
              entries: page1,
              "omnigent.ai:cursor": "cur-p2",
              updated: currentAsOf,
            });
          }
          if (cursor === "cur-p2" && failPage2Once) {
            failPage2Once = false;
            return new Response("boom", { status: 500 });
          }
          return Response.json({ entries: page2, updated: currentAsOf });
        }
        expect(url.searchParams.get("order")).toBe("scope");
        expect(url.searchParams.get("limit")).toBe("200");
        return Response.json({ entries: [makeTask("open-1")], updated: currentAsOf });
      }
      throw new Error(`Unexpected fetch: ${raw}`);
    });

    renderTree({ initialPath: "/?project=proj-retry&group=OMN-R" });
    expect(await screen.findByText("Task r-0")).toBeTruthy();
    fireEvent.click(screen.getByText("Earlier · 176 more within 30 days (10 per page)"));
    expect(await screen.findByText("Task p1-0")).toBeTruthy();

    // Click Next -> fails once; Retry must retry cur-p2 (Page 2), NOT cur-p1!
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    const retryBtn = await screen.findByRole("button", { name: "Try again" });
    fireEvent.click(retryBtn);
    expect(await screen.findByText("Task p2-0")).toBeTruthy();
    expect(screen.getByText("Page 2 / 18")).toBeTruthy();

    // Advance tree asOf by 30 minutes across the 7-day boundary of the 10th recent item
    // and refetch treeQuery: Page 2 MUST stay open with zero reset or extra closed fetch!
    currentAsOf = new Date(Date.parse(NOW_ISO) + 30 * 60_000).toISOString();
    await clients[0].invalidateQueries({ queryKey: ["taskBoard", "tree"] });
    await waitFor(() => expect(screen.getByText("Page 2 / 18")).toBeTruthy());
    expect(screen.getByText("Task p2-0")).toBeTruthy();
    expect(cursorsRequested).toEqual([null, "cur-p1", "cur-p2", "cur-p2"]);

    // Verify URL filter helpers preserve explicit empty group="" for Ungrouped History handoff
    // and taskScopeGroupId maps native compatibility group.id === project back to "".
    const written = writeBoardFilters(new URLSearchParams(), { project: "proj-retry", group: "" });
    expect(written.get("project")).toBe("proj-retry");
    expect(written.has("group")).toBe(true);
    expect(readBoardFilters(written)).toEqual({ project: "proj-retry", group: "" });
    expect(
      taskScopeGroupId(
        makeTask("nat-1", {
          "omnigent.ai:source": "native",
          "omnigent.ai:project": "proj-native-1",
          "omnigent.ai:group": { id: "proj-native-1", name: "Native Project" },
        }),
      ),
    ).toBe("");
  });

  it("expands cross-status children in place and resets timeline fold on project switch", async () => {
    const parentDoing = makeTask("parent-doing", {
      "omnigent.ai:project": "proj-cross-a",
      "omnigent.ai:key": "PAR-1",
      title: "In-progress Epic",
      progress: "in-process",
    });
    const childFuture = makeTask("child-future", {
      "omnigent.ai:project": "proj-cross-a",
      "omnigent.ai:key": "CHD-2",
      title: "Up-next Child",
      progress: "needs-action",
      relatedTo: { "parent-doing": { relation: { parent: true } } },
      "omnigent.ai:relatedTargets": {
        "parent-doing": { source: "feed", uid: "parent-doing" },
      },
    });
    const overviewProjects: string[] = [];

    mocks.fetch.mockImplementation(async (raw: string) => {
      const url = new URL(raw, "https://example.com");
      if (url.pathname === "/v1/me/tasks/follows") {
        return Response.json({ follows: [], notices: [] });
      }
      if (url.pathname === "/v1/me/tasks/tree") {
        const openProject = url.searchParams.get("project") ?? "proj-cross-a";
        return Response.json({
          asOf: NOW_ISO,
          openProject,
          openGroup: null,
          projects: [
            {
              key: "proj-cross-a",
              name: "Cross Alpha",
              open: 2,
              activeOpen: openProject === "proj-cross-a" ? 2 : null,
              shelved: 0,
              now: openProject === "proj-cross-a" ? 2 : null,
              wait: 0,
              run: 0,
              nowComputed: openProject === "proj-cross-a",
              series: [
                {
                  id: "OMN",
                  name: "Omnigent Core",
                  open: 2,
                  activeOpen: openProject === "proj-cross-a" ? 2 : null,
                  shelved: 0,
                  now: openProject === "proj-cross-a" ? 2 : null,
                  wait: 0,
                  run: 0,
                },
              ],
            },
            {
              key: "proj-cross-b",
              name: "Cross Beta",
              open: 1,
              activeOpen: openProject === "proj-cross-b" ? 1 : null,
              shelved: 0,
              now: openProject === "proj-cross-b" ? 1 : null,
              wait: 0,
              run: 0,
              nowComputed: openProject === "proj-cross-b",
              series: [],
            },
          ],
          seriesDone: null,
        });
      }
      if (url.pathname === "/v1/me/tasks") {
        const proj = url.searchParams.get("project");
        return Response.json({
          entries:
            proj === "proj-cross-b"
              ? [makeTask("beta-1", { "omnigent.ai:project": "proj-cross-b", title: "Beta Work" })]
              : [parentDoing, childFuture],
          updated: NOW_ISO,
        });
      }
      if (url.pathname === "/v1/me/tasks/overview") {
        overviewProjects.push(url.searchParams.get("project") ?? "");
        return Response.json({
          asOf: NOW_ISO,
          project: url.searchParams.get("project"),
          tiles: {
            done24: 0,
            done24Projects: 0,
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
            pastFrom: NOW_ISO,
            now: NOW_ISO,
            futureTo: NOW_ISO,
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
        });
      }
      throw new Error(`Unexpected fetch: ${raw}`);
    });

    renderTree({
      sessions: [
        {
          id: "s-stopped",
          status: "idle",
          liveness: "stopped",
          host_online: true,
          runner_online: true,
        } as BoardSession,
      ],
    });
    expect(await screen.findByText("In-progress Epic")).toBeTruthy();
    // In-progress parent exposes expand button for its up-next child loaded in the same scope.
    const expandBtn = screen.getByRole("button", { name: "Expand child tasks" });
    fireEvent.click(expandBtn);
    expect(screen.getAllByText("Up-next Child").length).toBeGreaterThanOrEqual(2);

    // Expand Alpha's timeline fold, then switch to Beta: Beta's fold MUST stay collapsed!
    fireEvent.click(screen.getByText("Project timeline"));
    expect(await screen.findByRole("button", { name: "Expand timeline" })).toBeTruthy();
    expect(overviewProjects).toEqual(["proj-cross-a"]);

    fireEvent.click(screen.getByRole("button", { name: /Cross Beta/ }));
    expect(await screen.findByText("Beta Work")).toBeTruthy();
    expect(overviewProjects).toEqual(["proj-cross-a"]);
  });

  it("expands child tasks in place and keeps project timeline lazy until opened", async () => {
    const onExpandTimeline = vi.fn();
    const parent = makeTask("parent-1", {
      "omnigent.ai:key": "PAR-1",
      title: "Parent Epic",
    });
    const child = makeTask("child-1", {
      "omnigent.ai:key": "CHD-1",
      title: "Child Slice",
      relatedTo: { "parent-1": { relation: { parent: true } } },
      "omnigent.ai:relatedTargets": { "parent-1": { source: "feed", uid: "parent-1" } },
    });

    const overviewCalls: string[] = [];
    mocks.fetch.mockImplementation(async (raw: string) => {
      const url = new URL(raw, "https://example.com");
      if (url.pathname === "/v1/me/tasks/follows") {
        return Response.json({ follows: [], notices: [] });
      }
      if (url.pathname === "/v1/me/tasks/tree") {
        return Response.json({
          asOf: NOW_ISO,
          openProject: "proj-alpha",
          openGroup: null,
          projects: [
            {
              key: "proj-alpha",
              name: "Alpha",
              open: 2,
              activeOpen: 2,
              shelved: 0,
              now: 2,
              wait: 0,
              run: 0,
              nowComputed: true,
              series: [
                {
                  id: "OMN",
                  name: "Core",
                  open: 2,
                  activeOpen: 2,
                  shelved: 0,
                  now: 2,
                  wait: 0,
                  run: 0,
                },
              ],
            },
          ],
          seriesDone: null,
        });
      }
      if (url.pathname === "/v1/me/tasks") {
        return Response.json({ entries: [parent, child], updated: NOW_ISO });
      }
      if (url.pathname === "/v1/me/tasks/overview") {
        overviewCalls.push(raw);
        const pastFrom = new Date(NOW - 24 * HOUR).toISOString();
        const futureTo = new Date(NOW + 12 * HOUR).toISOString();
        const buckets = (n: number, h: number) =>
          Array.from({ length: n }, (_, index) => ({
            index,
            from: new Date(NOW - 24 * HOUR + index * h * HOUR).toISOString(),
            to: new Date(NOW - 24 * HOUR + (index + 1) * h * HOUR).toISOString(),
            count: 0,
            items: [],
          }));
        return Response.json({
          asOf: NOW_ISO,
          project: "proj-alpha",
          tiles: {
            done24: 0,
            done24Projects: 0,
            now: 2,
            otherOpen: 0,
            shelved: 0,
            stalled: 0,
            waitingTasks: 0,
            runningTasks: 0,
          },
          waiting: { decide: [], stalled: [] },
          now: { total: 2, items: [] },
          timeline: {
            pastFrom,
            now: NOW_ISO,
            futureTo,
            done24Total: 0,
            started24Total: 0,
            done6h: buckets(4, 6),
            done2h: buckets(12, 2),
            started6h: buckets(4, 6),
            started3h: buckets(8, 3),
            earlier: { count: 0, items: [] },
            future12h: { count: 0, items: [] },
            later: { count: 0, items: [] },
            unplannedTodo: { count: 0, items: [] },
            sourcesWithoutPlanned: [],
          },
          projects: [],
        });
      }
      throw new Error(`Unexpected fetch: ${raw}`);
    });

    renderTree({ onExpandTimeline });

    expect(await screen.findByText("Parent Epic")).toBeTruthy();
    // Child is hidden until expanded in place.
    expect(screen.queryByText("Child Slice")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand child tasks" }));
    expect(screen.getByText("Child Slice")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Collapse child tasks" }));
    expect(screen.queryByText("Child Slice")).toBeNull();

    // Timeline fold is lazy: zero overview requests while collapsed.
    expect(overviewCalls).toHaveLength(0);
    fireEvent.click(screen.getByText("Project timeline"));
    await waitFor(() => expect(overviewCalls).toHaveLength(1));
    expect(overviewCalls[0]).toContain("project=proj-alpha");

    fireEvent.click(await screen.findByRole("button", { name: "Expand timeline" }));
    expect(onExpandTimeline).toHaveBeenCalledWith("proj-alpha");
    expect(taskIdentity(parent)).toBe(JSON.stringify(["feed", "parent-1"]));
  });
});
