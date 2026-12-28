import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { SESSION_NAVIGATION_STORAGE_KEY } from "@/lib/sessionNavigationPreferences";
import { TASK_BOARD_PREFERENCES_EVENT } from "@/lib/userPreferencesSync";
import type * as IdentityModule from "@/lib/identity";
import type * as HostModule from "@/lib/host";
import { TaskBoardRoute } from "./TaskBoardRoute";
import { TaskBoardSettings } from "./TaskBoardSettings";
import { createTaskBoardText } from "./taskBoardText";
import { taskBoardFixture } from "./taskBoardFixtures";
import { BOARD_PREFERENCES_KEY } from "./taskBoardPreferences";
import { ROUTE_VIEW_KEY } from "./taskBoardRouteView";
import { taskProgress, type BoardTask, type TaskSource } from "./taskBoardData";
import * as boardAttentionData from "./boardAttentionData";
import { boardSessionDetailKey, type BoardSession } from "./taskBoardNative";
import { usageBoardData } from "@/pages/usageBoard/usageBoardFixtures";
import type { UsageOverview } from "@/pages/usageBoard/usageBoardData";

const mocks = vi.hoisted(() => ({
  info: { task_board_enabled: true } as
    { task_board_enabled: boolean; task_board_native_attention_enabled?: boolean } | "loading",
  fetch: vi.fn(),
  tasks: vi.fn(),
  sessions: [] as BoardSession[],
  prompts: {} as Record<string, unknown[]>,
  promptRevisions: {} as Record<string, string>,
  quota: null as UsageOverview | null,
  hosts: [] as { host_id: string; name: string }[],
  server: "server-a",
  viewer: "viewer-a" as string | null,
  identityListeners: new Set<() => void>(),
}));
vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => mocks.info }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (...args: unknown[]) => mocks.fetch(...args),
  getCurrentUserId: () => mocks.viewer,
  resolveIdentity: async () => mocks.viewer,
  subscribeIdentity: (listener: () => void) => {
    mocks.identityListeners.add(listener);
    return () => mocks.identityListeners.delete(listener);
  },
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => mocks.server,
}));
const clients: QueryClient[] = [];
const sockets: { send: ReturnType<typeof vi.fn>; onmessage?: (event: { data: string }) => void }[] =
  [];
function renderBoard(historyControls?: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        {historyControls}
        <TaskBoardRoute />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}
function enableBoard(view = "sessions") {
  localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: true }));
  localStorage.setItem(BOARD_PREFERENCES_KEY, JSON.stringify({ defaultView: view }));
}
function holdListResponse() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((finish) => {
    resolve = finish;
  });
  return { promise, resolve };
}
function emptyOverviewPayload() {
  const now = Date.now();
  const pastFrom = new Date(now - 24 * 3600_000).toISOString();
  const futureTo = new Date(now + 12 * 3600_000).toISOString();
  const makeBuckets = (n: number, h: number) =>
    Array.from({ length: n }, (_, index) => ({
      index,
      from: new Date(now - 24 * 3600_000 + index * h * 3600_000).toISOString(),
      to: new Date(now - 24 * 3600_000 + (index + 1) * h * 3600_000).toISOString(),
      count: 0,
      items: [],
    }));
  return {
    asOf: new Date(now).toISOString(),
    project: null,
    tiles: {
      done24: 0,
      done24Projects: 0,
      now: 0,
      otherOpen: 0,
      shelved: 0,
      stalled: 0,
      waitingTasks: 0,
      runningTasks: 0,
    },
    waiting: { decide: [], stalled: [] },
    now: { total: 0, items: [] },
    timeline: {
      pastFrom,
      now: new Date(now).toISOString(),
      futureTo,
      done24Total: 0,
      started24Total: 0,
      done6h: makeBuckets(4, 6),
      done2h: makeBuckets(12, 2),
      started6h: makeBuckets(4, 6),
      started3h: makeBuckets(8, 3),
      earlier: { count: 0, items: [] },
      future12h: { count: 0, items: [] },
      later: { count: 0, items: [] },
      unplannedTodo: { count: 0, items: [] },
      sourcesWithoutPlanned: [],
    },
    projects: [],
  };
}
function report(
  tasks: BoardTask[],
  sources: TaskSource[] = [
    { id: "tracker", name: "Example tracker", source: "https://tracker.example.com" },
  ],
) {
  mocks.tasks.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.com");
    if (url.pathname.endsWith("/overview")) return Response.json(emptyOverviewPayload());
    if (url.pathname.endsWith("/tree")) {
      const openProject = url.searchParams.get("project");
      const openGroup = url.searchParams.get("group");
      const byProj = new Map<string, BoardTask[]>();
      for (const task of tasks) {
        if (["completed", "failed", "cancelled"].includes(taskProgress(task))) continue;
        const pk = task["omnigent.ai:project"] ?? `src:${task["omnigent.ai:source"]}`;
        byProj.set(pk, [...(byProj.get(pk) ?? []), task]);
      }
      const sourceNames = new Map(sources.map((s) => [s.id, s.name ?? s.id]));
      const projects = [...byProj.entries()].map(([key, list]) => {
        const computed = openProject === key;
        const bySer = new Map<string, BoardTask[]>();
        for (const task of list) {
          const gid = task["omnigent.ai:group"]?.id ?? "";
          bySer.set(gid, [...(bySer.get(gid) ?? []), task]);
        }
        return {
          key,
          name: key.startsWith("src:") ? (sourceNames.get(key.slice(4)) ?? key.slice(4)) : key,
          open: list.length,
          activeOpen: computed ? list.length : null,
          shelved: computed ? 0 : null,
          now: computed ? list.length : null,
          wait: computed ? 0 : null,
          run: computed ? list.length : null,
          nowComputed: computed,
          series: [...bySer.entries()].map(([id, items]) => ({
            id,
            name:
              items.find((i) => i["omnigent.ai:group"]?.name)?.["omnigent.ai:group"]?.name ??
              (id || null),
            open: items.length,
            activeOpen: computed ? items.length : null,
            shelved: computed ? 0 : null,
            now: computed ? items.length : null,
            wait: computed ? 0 : null,
            run: computed ? items.length : null,
          })),
        };
      });
      const closedInGroup =
        openProject !== null && openGroup !== null
          ? tasks.filter(
              (task) =>
                ["completed", "failed", "cancelled"].includes(taskProgress(task)) &&
                (task["omnigent.ai:project"] ?? `src:${task["omnigent.ai:source"]}`) ===
                  openProject &&
                (task["omnigent.ai:group"]?.id ?? "") === openGroup,
            )
          : [];
      return Response.json({
        asOf: new Date().toISOString(),
        openProject,
        openGroup,
        projects,
        seriesDone:
          openProject !== null && openGroup !== null
            ? { within7d: closedInGroup.length, within30d: closedInGroup.length, hasOlder: false }
            : null,
      });
    }
    if (url.pathname.endsWith("/sources")) return Response.json({ sources });
    if (url.pathname.endsWith("/by-session")) {
      const sid = url.searchParams.get("session") ?? "";
      return Response.json({
        session: sid,
        entries: tasks.filter(
          (task) =>
            (task["omnigent.ai:workedBy"] ?? []).some((span) => span.session === sid) ||
            (task["omnigent.ai:sourceDisplay"]?.sessions ?? []).some((s) => s.id === sid),
        ),
      });
    }
    if (url.pathname.endsWith("/item"))
      return Response.json(tasks.find((task) => task.uid === url.searchParams.get("uid")));
    const state = url.searchParams.get("state");
    const project = url.searchParams.get("project");
    const group = url.searchParams.get("group");
    return Response.json({
      entries: tasks.filter((task) => {
        const closed = ["completed", "failed", "cancelled"].includes(taskProgress(task));
        if (state === "closed" && !closed) return false;
        if (state === "open" && closed) return false;
        if (
          project !== null &&
          (task["omnigent.ai:project"] ?? `src:${task["omnigent.ai:source"]}`) !== project
        )
          return false;
        if (group !== null && (task["omnigent.ai:group"]?.id ?? "") !== group) return false;
        return true;
      }),
      updated: new Date().toISOString(),
    });
  });
}
beforeEach(() => {
  mocks.info = { task_board_enabled: true };
  mocks.server = "server-a";
  mocks.viewer = "viewer-a";
  mocks.fetch.mockReset();
  mocks.tasks.mockReset();
  mocks.sessions = [];
  mocks.prompts = {};
  mocks.promptRevisions = {};
  mocks.quota = null;
  mocks.hosts = [];
  sockets.length = 0;
  localStorage.clear();
  localStorage.setItem(ROUTE_VIEW_KEY, JSON.stringify({ scope: "all", rows: "final" }));
  vi.stubGlobal(
    "WebSocket",
    class {
      send = vi.fn();
      onopen?: () => void;
      onclose?: () => void;
      onmessage?: (event: { data: string }) => void;
      constructor() {
        sockets.push(this);
        queueMicrotask(() => this.onopen?.());
      }
      close() {}
    },
  );
  mocks.fetch.mockImplementation(async (path: string) => {
    if (path.startsWith("/v1/me/tasks")) return mocks.tasks(path);
    const url = new URL(path, "https://example.com");
    if (url.pathname === "/v1/sessions")
      return Response.json({
        data: mocks.sessions.filter((session) =>
          url.searchParams.has("archived_only") ? session.archived : !session.archived,
        ),
        has_more: false,
        last_id: null,
      });
    if (url.pathname.endsWith("/items"))
      return Response.json({
        data: [{ type: url.pathname.includes("tool-running") ? "function_call" : "message" }],
      });
    if (url.pathname.startsWith("/v1/sessions/")) {
      const id = url.pathname.split("/").at(-1)!;
      return Response.json({
        ...mocks.sessions.find((session) => session.id === id),
        pending_elicitations: mocks.prompts[id] ?? [],
        pending_elicitation_key:
          mocks.promptRevisions[id] ??
          mocks.sessions.find((session) => session.id === id)?.pending_elicitation_key,
      });
    }
    if (url.pathname === "/v1/system/status")
      return Response.json({ hosts: mocks.hosts, findings: [], level: "ok" });
    if (url.pathname === "/v1/me/usage") return Response.json(mocks.quota ?? { accounts: [] });
    if (url.pathname === "/v1/me/usage/activity")
      return Response.json({ accounts: [{ account: "account-0", totals: { cost_usd: 123.456 } }] });
    if (url.pathname === "/v1/scheduled-tasks") return Response.json({ scheduled_tasks: [] });
    if (url.pathname.endsWith("/file-state"))
      return Response.json({ state: "present", path: url.searchParams.get("path"), type: "file" });
    throw new Error(`Unexpected board read: ${path}`);
  });
  report([]);
});
afterEach(() => {
  cleanup();
  clients.forEach((client) => client.clear());
  clients.length = 0;
  vi.unstubAllGlobals();
});

it("sums the period counters, usage and account spend in the History summary", async () => {
  enableBoard("history");
  const day = new Date();
  const stamp = `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, "0")}-${String(
    day.getDate(),
  ).padStart(2, "0")}`;
  mocks.tasks.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.test");
    if (url.pathname.endsWith("/counts"))
      return Response.json({
        closed: 6,
        opened: 0,
        done: 4,
        failed: 1,
        cancelled: 1,
        groups: 2,
        projects: [
          {
            project: "src:tracker",
            closed: 5,
            opened: 0,
            done: 3,
            failed: 1,
            cancelled: 1,
            groups: 1,
          },
          {
            project: "src:quiet",
            closed: 1,
            opened: 0,
            done: 1,
            failed: 0,
            cancelled: 0,
            groups: 1,
          },
        ],
        days: [
          {
            day: stamp,
            project: "src:tracker",
            closed: 5,
            opened: 0,
            done: 3,
            failed: 1,
            cancelled: 1,
          },
          {
            day: stamp,
            project: "src:quiet",
            closed: 1,
            opened: 0,
            done: 1,
            failed: 0,
            cancelled: 0,
          },
        ],
      });
    if (url.pathname.endsWith("/summary"))
      return Response.json({
        projects: [
          {
            project: "src:tracker",
            open: 1,
            done: 4,
            cancelled: 2,
            firstAt: new Date(Date.now() - 10 * 86_400_000).toISOString(),
            lastDoneAt: new Date().toISOString(),
          },
          {
            project: "src:quiet",
            open: 1,
            done: 1,
            cancelled: 0,
            firstAt: null,
            lastDoneAt: null,
          },
        ],
      });
    if (url.pathname.endsWith("/project-usage"))
      return Response.json({
        projects: [
          {
            project_id: "src:tracker",
            cost_usd: 12.5,
            input_tokens: 10,
            cached_tokens: 0,
            cache_write_tokens: 0,
            output_tokens: 5,
            total_tokens: 15,
            active_seconds: 7200,
            active_since: "2026-12-09",
            first_day: "2026-12-01",
            last_day: "2026-12-09",
            models: {},
          },
        ],
        truncated: false,
      });
    if (url.pathname.endsWith("/account-spend"))
      return Response.json({ cost_usd: 20.5, priced_days: 3 });
    if (url.pathname.endsWith("/search/options"))
      return Response.json({ hosts: [], agents: [], series: [] });
    return Response.json({ entries: [], sources: [] });
  });
  renderBoard();
  fireEvent.click(await screen.findByRole("radio", { name: "Summary" }));
  const summary = await screen.findByRole("region", { name: "Summary" });
  // KPI strip: the period's task split, all-time progress, period time, attributed and account cost.
  const kpis = summary.querySelector(".hq-kpis") as HTMLElement;
  await within(kpis).findByText(/2 Projects · 2 series/);
  expect(within(kpis).getByText("6")).toBeTruthy();
  expect(within(kpis).getByText("71%")).toBeTruthy();
  expect(within(kpis).getByText("2h")).toBeTruthy();
  expect(within(kpis).getByText("$12.50")).toBeTruthy();
  expect(within(kpis).getByText("$20.50")).toBeTruthy();
  const rows = [...summary.querySelectorAll(".s-project")];
  expect(rows[0].textContent).toContain("tracker");
  expect(rows[0].textContent).toContain("Worked 10 days");
  expect(rows[0].querySelector(".s-strip")).toBeTruthy();
  expect(rows[1].textContent).toContain("quiet");
  // The project's usage is not recorded, so its row shows a dash.
  expect(rows[1].textContent).toContain("—");
});

it("opens the former Log view as History on the Query tab without querying tasks or summary", async () => {
  enableBoard("log");
  mocks.tasks.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.test");
    if (url.pathname.endsWith("/summary"))
      return Response.json({
        projects: [
          {
            project: "src:closed-only",
            open: 0,
            done: 3,
            cancelled: 0,
            firstAt: "2026-10-01T00:00:00Z",
            lastDoneAt: "2026-11-01T00:00:00Z",
          },
        ],
      });
    if (url.pathname.endsWith("/counts"))
      return Response.json({
        closed: 3,
        opened: 0,
        done: 3,
        failed: 0,
        cancelled: 0,
        groups: 1,
        projects: [
          {
            project: "src:closed-only",
            closed: 3,
            opened: 0,
            done: 3,
            failed: 0,
            cancelled: 0,
            groups: 1,
          },
        ],
        days: [
          {
            day: new Date().toISOString().slice(0, 10),
            project: "src:closed-only",
            closed: 3,
            opened: 0,
            done: 3,
            failed: 0,
            cancelled: 0,
          },
        ],
      });
    if (url.pathname.endsWith("/project-usage")) return new Response(null, { status: 404 });
    if (url.pathname.endsWith("/search/options"))
      return Response.json({ hosts: ["alpha"], agents: ["claude"], series: ["old-series"] });
    return Response.json({ entries: [], sources: [] });
  });
  renderBoard();
  expect((await screen.findByRole("radio", { name: "History" })).getAttribute("aria-checked")).toBe(
    "true",
  );
  expect(screen.queryByRole("radio", { name: "Log" })).toBeNull();
  // Sub-tab 1 (default) is Query; Sub-tab 2 is Summary.
  const subTabs = within(
    await screen.findByRole("radiogroup", { name: "History view" }),
  ).getAllByRole("radio");
  expect(subTabs.map((tab) => tab.textContent?.trim())).toEqual(["Query", "Summary"]);
  expect(subTabs[0].getAttribute("aria-checked")).toBe("true");
  expect(subTabs[1].getAttribute("aria-checked")).toBe("false");
  expect(
    screen.queryByText("Nothing is loaded until you search or pick a common query."),
  ).toBeNull();
  const paths = () =>
    mocks.tasks.mock.calls.map(([path]) => new URL(path, "https://example.test").pathname);
  expect(paths().filter((p) => p === "/v1/me/tasks/search")).toHaveLength(0);
  expect(paths().filter((p) => p === "/v1/me/tasks/search/options")).toHaveLength(0);
  expect(paths().filter((p) => p === "/v1/me/tasks/summary")).toHaveLength(0);
  expect(paths().filter((p) => p === "/v1/me/tasks/counts")).toHaveLength(0);
  expect(paths().filter((p) => p === "/v1/me/tasks/project-usage")).toHaveLength(0);
  // Focusing the Project dropdown lazily loads closed-only projects from /summary.
  fireEvent.focus(screen.getByRole("combobox", { name: "Project" }));
  expect(await screen.findByRole("option", { name: "closed-only" })).toBeTruthy();
  // Focusing the Series dropdown lazily loads options including archived series.
  fireEvent.focus(screen.getByRole("combobox", { name: "Series" }));
  expect(await screen.findByRole("option", { name: "old-series" })).toBeTruthy();
  // Switching to Sub-tab 2 (Summary) reads the day-bucketed counters once per window and
  // shows the KPI strip plus one row per project; without per-project usage cost reads "—".
  fireEvent.click(subTabs[1]);
  const summary = await screen.findByRole("region", { name: "Summary" });
  await within(summary.querySelector(".hq-kpis") as HTMLElement).findByText(
    /1 Projects · 1 series/,
  );
  expect(summary.querySelectorAll(".s-project")).toHaveLength(1);
  expect(summary.textContent).toContain("—");
  const countsCalls = mocks.tasks.mock.calls
    .map(([path]) => new URL(path, "https://example.test"))
    .filter((url) => url.pathname === "/v1/me/tasks/counts");
  expect(countsCalls.length).toBeGreaterThan(0);
  expect(countsCalls.every((url) => url.searchParams.get("bucket") === "day")).toBe(true);
  expect(
    countsCalls.every(
      (url) => url.searchParams.get("from") !== null && url.searchParams.get("to") !== null,
    ),
  ).toBe(true);
});

it("queries history through the real page and opens an archived task", async () => {
  enableBoard("history");
  const archived: BoardTask = {
    uid: "archive",
    title: "Archive recovery",
    progress: "completed",
    "omnigent.ai:source": "tracker",
    "omnigent.ai:sourceGeneration": "gen-archive",
    "omnigent.ai:key": "AR-1",
    "omnigent.ai:gone": { at: "2020-02-01T00:00:00Z" },
    progressUpdated: new Date().toISOString(),
  };
  const liveClosed: BoardTask = {
    uid: "live-closed",
    title: "Live closed task",
    progress: "completed",
    "omnigent.ai:source": "tracker",
    "omnigent.ai:key": "LV-1",
    progressUpdated: new Date().toISOString(),
  };
  let usageCalls = 0;
  mocks.tasks.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.test");
    if (url.pathname.endsWith("/sources"))
      return Response.json({
        sources: [
          {
            id: "tracker",
            name: "Tracker",
            source: null,
            snapshot: {
              id: "snap-old",
              sourceGeneration: "gen-old",
              asOf: "2026-11-01T00:00:00Z",
              phase: "published",
            },
          },
        ],
      });
    if (url.pathname.endsWith("/sources/tracker/display"))
      return Response.json({
        snapshot: {
          id: "snap-new",
          sourceGeneration: "gen-new",
          asOf: "2026-12-08T00:00:00Z",
          phase: "published",
        },
        display: {
          version: 1,
          asOf: "2026-12-08T00:00:00Z",
          timeZone: "UTC",
          identity: { label: "Tracker Archive" },
        },
      });
    if (url.pathname.endsWith("/search/options"))
      return Response.json({ hosts: ["alpha"], agents: ["claude"], series: ["arch-s"] });
    if (url.pathname.endsWith("/search"))
      return Response.json(
        url.searchParams.has("cursor")
          ? { entries: [{ ...archived, uid: "second", title: "Second page" }], more: false }
          : { entries: [archived, liveClosed], more: true, cursor: "next" },
      );
    if (url.pathname.endsWith("/summary"))
      return Response.json({
        projects: [
          {
            project: "src:tracker",
            open: 1,
            done: 4,
            cancelled: 0,
            firstAt: "2026-10-01T00:00:00Z",
            lastDoneAt: new Date().toISOString(),
          },
        ],
      });
    if (url.pathname.endsWith("/project-usage")) {
      usageCalls += 1;
      if (usageCalls === 1) return new Response(null, { status: 500 });
      return Response.json({ projects: [], truncated: true });
    }
    if (url.pathname.endsWith("/counts"))
      return Response.json({
        closed: 3,
        opened: 0,
        done: 3,
        failed: 0,
        cancelled: 0,
        groups: 1,
        projects: [
          {
            project: "src:closed-only",
            closed: 3,
            opened: 0,
            done: 3,
            failed: 0,
            cancelled: 0,
            groups: 1,
          },
        ],
        days: [
          {
            day: new Date().toISOString().slice(0, 10),
            project: "src:closed-only",
            closed: 3,
            opened: 0,
            done: 3,
            failed: 0,
            cancelled: 0,
          },
        ],
      });
    if (url.pathname.endsWith("/item"))
      return Response.json(url.searchParams.get("uid") === "live-closed" ? liveClosed : archived);
    if (url.pathname.endsWith("/history")) return Response.json({ entries: [] });
    return Response.json({ entries: [liveClosed], updated: new Date().toISOString() });
  });
  const view = renderBoard();
  // History opens on Query first; switching to Summary reads the day-bucketed counters.
  fireEvent.click(await screen.findByRole("radio", { name: "Summary" }));
  const summaryRegion = await screen.findByRole("region", { name: "Summary" });
  // The failed usage read still shows the period numbers; its retry reveals a partial rollup.
  const usageAlert = await within(summaryRegion).findByText("Could not read the project summary.");
  fireEvent.click(within(usageAlert).getByRole("button", { name: "Try again" }));
  expect(
    await within(summaryRegion).findByText(
      "Per-project cost and running time are partial because usage reached the server row limit.",
    ),
  ).toBeTruthy();
  expect(within(summaryRegion).getByText(/1 Projects · 1 series/)).toBeTruthy();
  const countsCalls = mocks.tasks.mock.calls
    .map(([path]) => new URL(path, "https://example.test"))
    .filter((url) => url.pathname === "/v1/me/tasks/counts");
  expect(countsCalls.some((url) => url.searchParams.get("bucket") === "day")).toBe(true);
  // The trailing control on a Summary project row hands off to Query for that project.
  const projectRow = summaryRegion.querySelector(".s-project") as HTMLElement;
  fireEvent.click(within(projectRow).getByRole("button", { name: "Query this project's tasks" }));
  // Reset to a text-only search without bounds to verify the guard still fires.
  fireEvent.change(screen.getByRole("combobox", { name: "Project" }), { target: { value: "" } });
  fireEvent.change(screen.getByRole("searchbox", { name: "Search tasks" }), {
    target: { value: "archive" },
  });
  const countBeforeUnbounded = mocks.tasks.mock.calls
    .map(([path]) => new URL(path, "https://example.test"))
    .filter((url) => url.pathname === "/v1/me/tasks/search").length;
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(
    screen.getByText("Add a project, series, host, agent or time range to search text."),
  ).toBeTruthy();
  const searches = () =>
    mocks.tasks.mock.calls
      .map(([path]) => new URL(path, "https://example.test"))
      .filter((url) => url.pathname === "/v1/me/tasks/search");
  expect(searches()).toHaveLength(countBeforeUnbounded);
  fireEvent.click(screen.getByRole("button", { name: "Done in the last 24 hours" }));
  const trigger = await screen.findByRole("button", { name: "Archive recovery" });
  await waitFor(() => expect(searches()).toHaveLength(countBeforeUnbounded + 1));
  expect(searches().at(-1)?.searchParams.get("state")).toBe("done");
  expect(searches().at(-1)?.searchParams.get("sort")).toBe("end");
  expect(searches().at(-1)?.searchParams.has("from")).toBe(true);
  expect(screen.getByText("Archived")).toBeTruthy();
  expect(
    within(screen.getByRole("region", { name: "Query" })).getByRole("status").textContent,
  ).toContain("more than 2");
  // Clicking a non-button cell on an archived row opens one detail, pins /item and /display
  // to the archived row's sourceGeneration (without stale snapshot), and restores focus on close.
  fireEvent.click(screen.getByText("AR-1"));
  const detail = await screen.findByRole("region", { name: "Details: Archive recovery" });
  expect(view.container.querySelectorAll(".tb-dc")).toHaveLength(1);
  expect(
    await within(detail).findByText(
      "Archived copy from Tracker Archive — the source no longer lists this task.",
    ),
  ).toBeTruthy();
  const archivedItemRead = mocks.tasks.mock.calls
    .map(([path]) => new URL(path, "https://example.test"))
    .find(
      (url) => url.pathname === "/v1/me/tasks/item" && url.searchParams.get("uid") === "archive",
    );
  expect(archivedItemRead?.searchParams.has("snapshot")).toBe(false);
  expect(archivedItemRead?.searchParams.get("source_generation")).toBe("gen-archive");
  const archivedDisplayRead = mocks.tasks.mock.calls
    .map(([path]) => new URL(path, "https://example.test"))
    .filter((url) => url.pathname === "/v1/me/tasks/sources/tracker/display")
    .at(-1);
  expect(archivedDisplayRead?.searchParams.has("snapshot")).toBe(false);
  expect(archivedDisplayRead?.searchParams.get("source_generation")).toBe("gen-archive");
  fireEvent.click(within(detail).getByRole("button", { name: "Close" }));
  expect(view.container.querySelectorAll(".tb-dc")).toHaveLength(0);
  expect(document.activeElement).toBe(trigger);
  // Clicking a row whose task is also in the live board opens one detail (no duplication).
  fireEvent.click(screen.getByText("LV-1"));
  const liveDetail = await screen.findByRole("region", { name: "Details: Live closed task" });
  expect(view.container.querySelectorAll(".tb-dc")).toHaveLength(1);
  fireEvent.click(within(liveDetail).getByRole("button", { name: "Close" }));
  expect(view.container.querySelectorAll(".tb-dc")).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByRole("button", { name: "Second page" })).toBeTruthy();
  expect(searches().at(-1)?.searchParams.get("cursor")).toBe("next");
  fireEvent.click(screen.getByRole("button", { name: /^Key/ }));
  await waitFor(() => expect(searches().at(-1)?.searchParams.get("sort")).toBe("key"));
  expect(searches().at(-1)?.searchParams.has("cursor")).toBe(false);
}, 20_000);

it("keeps deployment and user gates ahead of every read", () => {
  mocks.info = { task_board_enabled: false };
  const view = renderBoard();
  expect(screen.getByRole("heading", { name: "Task board is off on this server" })).toBeTruthy();
  expect(mocks.fetch).not.toHaveBeenCalled();
  view.unmount();
  mocks.info = { task_board_enabled: true };
  localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: false }));
  renderBoard();
  expect(screen.getByRole("link", { name: "Turn it on in Settings" }).getAttribute("href")).toBe(
    "/settings/general#task-board-settings",
  );
  expect(mocks.fetch).not.toHaveBeenCalled();
});
it("opens an empty board with source management in Settings", async () => {
  localStorage.setItem(BOARD_PREFERENCES_KEY, JSON.stringify({ defaultView: "routes" }));
  renderBoard();
  expect(await screen.findByRole("heading", { name: "No tasks yet" })).toBeTruthy();
  expect(
    screen.getByRole("link", { name: "Manage task sources in Settings" }).getAttribute("href"),
  ).toBe("/settings/general#task-board-settings");
  expect(screen.queryByText("/v1/me/tasks/sources/{source_id}")).toBeNull();
});
it("defaults to native parent/child sessions and watches without device activity", async () => {
  enableBoard();
  const fixture = taskBoardFixture();
  mocks.sessions = fixture.sessions.map((session) =>
    session.archived ? { ...session, archived_at: Date.now() / 1000 } : session,
  );
  renderBoard();
  const region = await screen.findByRole("region", { name: "Sessions" });
  expect(await within(region).findByText("Verifying resumed chunks")).toBeTruthy();
  const childRow = within(region).getByRole("button", {
    name: "Session details: Check retry behaviour",
  });
  expect(childRow).toHaveClass("child");
  fireEvent.click(childRow);
  const side = screen.getByRole("complementary", { name: "Selected item details" });
  expect(within(side).getByRole("link", { name: "Open session" }).getAttribute("href")).toBe(
    "/c/child",
  );
  fireEvent.click(within(side).getByRole("button", { name: "Close details panel" }));
  fireEvent.click(within(region).getByRole("button", { name: /All/ }));
  const archivedRow = await within(region).findByRole("button", {
    name: "Session details: Document the recovery path",
  });
  fireEvent.click(archivedRow);
  const reopened = screen.getByRole("complementary", { name: "Selected item details" });
  expect(
    (await within(reopened).findByRole("link", { name: "Open session" })).getAttribute("href"),
  ).toBe("/c/archived");
  await waitFor(() => expect(sockets[0]?.send).toHaveBeenCalled());
  expect(
    sockets.flatMap((socket) => socket.send.mock.calls.map(([body]) => JSON.parse(body))),
  ).toEqual([{ type: "watch", session_ids: ["child", "parent"] }]);
  const reads = mocks.fetch.mock.calls.map(([path]) => new URL(path, "https://example.com"));
  expect(
    reads
      .filter((url) => url.pathname === "/v1/sessions")
      .every((url) => url.searchParams.get("kind") === "any"),
  ).toBe(true);
  expect(
    reads.some(
      (url) => url.searchParams.has("archived_only") && url.searchParams.get("limit") === "20",
    ),
  ).toBe(true);
  expect(
    mocks.fetch.mock.calls.every(
      ([path, options]) =>
        !options ||
        ((String(path).includes("/overview") || String(path).includes("archived_only=true")) &&
          options.signal instanceof AbortSignal),
    ),
  ).toBe(true);
});
it("checks a quiet running session before reporting an exception and exempts a live tool", async () => {
  enableBoard();
  mocks.sessions = [
    {
      id: "quiet",
      title: "Quiet session",
      status: "running",
      updated_at: Date.now() / 1000 - 1300,
    },
    {
      id: "tool-running",
      title: "Tool session",
      status: "running",
      updated_at: Date.now() / 1000 - 1300,
    },
  ];
  renderBoard();
  const exceptions = await screen.findByRole("button", { name: "1 Exceptions" });
  fireEvent.click(exceptions);
  const panel = screen.getByRole("region", { name: "Exceptions" });
  expect(within(panel).getByRole("link", { name: /Quiet session/ })).toBeTruthy();
  expect(within(panel).queryByRole("link", { name: /Tool session/ })).toBeNull();
});
it("shows the usage block on the overview, keeps the last reading on a failed read and saves the order", async () => {
  enableBoard("overview");
  const overview = usageBoardData(),
    base = overview.accounts[0];
  mocks.quota = {
    ...overview,
    accounts: Array.from({ length: 5 }, (_, index) => ({
      ...base,
      id: `account-${index}`,
      display_name: `Account ${index + 1}`,
      windows: base.windows.map((reading) => ({
        ...reading,
        percent_used: index === 4 ? 93 : 10 + index,
      })),
    })),
  };
  renderBoard();
  const usage = await screen.findByRole("region", { name: "Usage" });
  expect(within(usage).getAllByRole("listitem")[0].textContent).toMatch(/Account 5.*93%/);
  fireEvent.click(within(usage).getByRole("button", { name: "Reorder" }));
  fireEvent.click(within(usage).getByRole("button", { name: "Move Account 4 up" }));
  expect(JSON.parse(localStorage.getItem(BOARD_PREFERENCES_KEY)!).quotaOrder).toEqual([
    "account-3",
    "account-4",
    "account-2",
    "account-1",
    "account-0",
  ]);
  expect(within(usage).getAllByRole("listitem")[0].textContent).toContain("Account 4");
  // A failed refresh keeps the last good reading on screen.
  const usageReads = () =>
    mocks.fetch.mock.calls.filter(([path]) => String(path).startsWith("/v1/me/usage")).length;
  const before = usageReads();
  mocks.fetch.mockImplementationOnce(async () => new Response("down", { status: 503 }));
  await act(async () => {
    await clients.at(-1)!.refetchQueries({ queryKey: ["taskBoard", "quota"] });
  });
  expect(usageReads()).toBe(before + 1);
  const kept = screen.getByRole("region", { name: "Usage" });
  expect(within(kept).getAllByRole("listitem")[1].textContent).toMatch(/Account 5.*93%/);
});
it("hides the usage block when usage is switched off for the server", async () => {
  enableBoard("overview");
  mocks.hosts = [{ host_id: "alpha", name: "alpha.example.test" }];
  const fetch = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation(async (path: string, ...rest: unknown[]) =>
    String(path).startsWith("/v1/me/usage")
      ? new Response("{}", { status: 404 })
      : fetch(path, ...rest),
  );
  renderBoard();
  expect(await screen.findByRole("region", { name: "Hosts" })).toBeTruthy();
  await waitFor(() =>
    expect(mocks.fetch.mock.calls.some(([path]) => String(path) === "/v1/me/usage")).toBe(true),
  );
  expect(screen.queryByRole("region", { name: "Usage" })).toBeNull();
});
it("maps source tasks to routes and keeps unsafe source URLs as text", async () => {
  enableBoard("routes");
  const nowIso = new Date().toISOString();
  const tasks: BoardTask[] = [
    {
      uid: "one",
      title: "Retry uploads",
      progress: "in-process",
      updated: nowIso,
      "omnigent.ai:source": "tracker",
      "omnigent.ai:key": "ENG-1",
      "omnigent.ai:group": { id: "v2", name: "Version two" },
      "omnigent.ai:workedBy": [{ session: "session-1", from: "2026-11-01T00:00:00Z" }],
      links: { page: { rel: "alternate", href: "https://tracker.example.com/one" } },
    },
    {
      uid: "two",
      title: "Remove old endpoint",
      progress: "cancelled",
      progressUpdated: nowIso,
      "omnigent.ai:resolution": "not_planned",
      "omnigent.ai:source": "tracker",
      "omnigent.ai:group": { id: "v2", name: "Version two" },
      links: { page: { rel: "alternate", href: "javascript:alert(1)" } },
    },
  ];
  report(tasks);
  renderBoard();
  expect(await screen.findByRole("button", { name: /Version two/ })).toBeTruthy();
  fireEvent.click(await screen.findByRole("button", { name: /Retry uploads/ }));
  const detail = await screen.findByRole("region", { name: "Details: Retry uploads" });
  expect(await within(detail).findByRole("link", { name: "Open report" })).toBeTruthy();
  // Select the Version two series in the tree to view its recent completed tasks.
  const nav = screen.getByRole("navigation", { name: "Projects and series" });
  fireEvent.click(within(nav).getByRole("button", { name: /Version two/ }));
  fireEvent.click(await screen.findByRole("button", { name: /Remove old endpoint/ }));
  const noPage = await screen.findByRole("region", { name: "Details: Remove old endpoint" });
  expect(within(noPage).queryByRole("link", { name: "Open report" })).toBeNull();
  expect(await within(noPage).findByText("This task is closed.")).toBeTruthy();
  expect(document.querySelector('a[href^="javascript:"]')).toBeNull();
  for (const [path, options] of mocks.fetch.mock.calls) {
    expect(options).toEqual(
      /^\/v1\/me\/tasks\/(tree|overview)/.test(String(path))
        ? { signal: expect.any(AbortSignal) }
        : undefined,
    );
  }
});
it("joins task waits with native prompts and opens real session links", async () => {
  enableBoard();
  const fixture = taskBoardFixture();
  mocks.sessions = fixture.sessions.map((row) =>
    row.id === "child"
      ? { ...row, pending_approval_ids: ["retry"], pending_elicitation_key: "retry-v1" }
      : row,
  );
  mocks.prompts.child = [{ elicitation_id: "retry", params: { message: "Approve retries?" } }];
  report(fixture.tasks, fixture.sources);
  renderBoard();
  await screen.findByRole("button", { name: /1 Waiting on me/ });
  fireEvent.click(screen.getByRole("button", { name: /1 Waiting on me/ }));
  const waiting = screen.getByRole("region", { name: "Waiting on me" });
  expect(
    within(waiting)
      .getByRole("link", { name: /Check retry behaviour/ })
      .getAttribute("href"),
  ).toBe("/c/child?elicitation=retry");
  fireEvent.click(screen.getByRole("radio", { name: "Tasks" }));
  const trigger = await screen.findByRole("button", { name: /Choose the retry budget/ });
  fireEvent.click(trigger);
  const detail = await screen.findByRole("region", { name: "Details: Choose the retry budget" });
  expect(within(detail).getByText("Approve a limit of three retries.")).toBeTruthy();
  expect(within(detail).getByText("Depends on")).toBeTruthy();
  fireEvent.click(within(detail).getByRole("button", { name: /ENG-123/ }));
  const changed = await screen.findByRole("region", {
    name: "Details: Recover interrupted uploads",
  });
  expect(within(changed).queryByText("65%")).toBeNull();
  expect(await within(changed).findByText("$1.90")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Back in details" }));
  expect(
    await screen.findByRole("region", { name: "Details: Choose the retry budget" }),
  ).toBeVisible();
});

it("uses socket liveness for file links and prefers live sessions over unknown ones", async () => {
  enableBoard();
  mocks.hosts = [
    { host_id: "station", name: "station.example.test" },
    { host_id: "other", name: "other.example.test" },
  ];
  const first = { id: "first", title: "First runner", status: "idle", host_id: "station" };
  const second = { id: "second", title: "Second runner", status: "idle", host_id: "station" };
  mocks.sessions = [first, second]; // HTTP and detail responses carry placement only.
  report([
    {
      uid: "files",
      title: "Review files",
      progress: "in-process",
      "omnigent.ai:source": "tracker",
      "omnigent.ai:waiting": { on: "user", note: "Review the changes" },
      "omnigent.ai:workedBy": [first, second].map(({ id }) => ({ session: id, from: "" })),
      "omnigent.ai:sourceDisplay": {
        version: 1,
        rows: mocks.hosts.map(({ host_id, name }) => ({
          id: host_id,
          label: "Notes",
          value: `/workspace/${host_id}.md`,
          file: { host: name },
        })),
      },
    },
  ]);
  renderBoard();
  fireEvent.click(await screen.findByRole("radio", { name: "Tasks" }));
  fireEvent.click(await screen.findByRole("button", { name: /Review files/ }));
  const detail = within(await screen.findByRole("region", { name: "Details: Review files" }));
  const emit = (type: string, items: BoardSession[]) =>
    act(() => sockets.at(-1)?.onmessage?.({ data: JSON.stringify({ type, items }) }));
  const live = { runner_online: true, host_online: true };
  // A file is checked on click; its panel link then follows the live session.
  for (const open of detail.getAllByRole("button", { name: "Open" })) fireEvent.click(open);
  expect(await detail.findAllByText("File is there")).toHaveLength(2);
  expect(detail.queryByRole("link", { name: "Open file in panel" })).toBeNull();
  emit("snapshot", [{ ...first, ...live }, second]);
  expect(await detail.findByRole("link", { name: "Open file in panel" })).toHaveAttribute(
    "href",
    "/c/first?file=%2Fworkspace%2Fstation.md",
  );

  const relocated = { ...first, host_id: "other", updated_at: 10 };
  mocks.sessions = [relocated, second];
  await act(() => clients[0].invalidateQueries({ queryKey: ["taskBoard", "sessions"] }));
  await waitFor(() =>
    expect(detail.queryByRole("link", { name: "Open file in panel" })).toBeNull(),
  );

  // A move invalidates the original observation even after a return to the same host.
  mocks.sessions = [{ ...first, updated_at: 11 }, second];
  await act(() => clients[0].invalidateQueries({ queryKey: ["taskBoard", "sessions"] }));
  expect(detail.queryByRole("link", { name: "Open file in panel" })).toBeNull();
  mocks.sessions = [{ ...relocated, updated_at: 12 }, second];
  await act(() => clients[0].invalidateQueries({ queryKey: ["taskBoard", "sessions"] }));

  emit("changed", [
    { ...relocated, ...live },
    { ...second, runner_online: false, host_online: true },
  ]);
  expect(await detail.findByRole("link", { name: "Open file in panel" })).toHaveAttribute(
    "href",
    "/c/first?file=%2Fworkspace%2Fother.md",
  );
  emit("changed", [{ ...relocated, runner_online: false, host_online: true }]);
  await waitFor(() =>
    expect(detail.queryByRole("link", { name: "Open file in panel" })).toBeNull(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Close details panel" }));
  expect(screen.getByRole("button", { name: "0 Waiting on me" })).toBeTruthy();
});
it("counts user-visible cards once and updates after a parent passes an approval", async () => {
  enableBoard();
  const now = Date.now() / 1000;
  const question = {
    elicitation_id: "question",
    params: { message: "Which branch?", async_kind: "question" },
  };
  const approval = (state: string) => ({
    elicitation_id: "approval",
    params: {
      message: "Approve the operation?",
      target_session_id: "child",
      triage: { state, offer_id: "offer", root_session_id: "parent", mode: "answer" },
    },
  });
  const parent = {
    id: "parent",
    status: "idle",
    updated_at: now,
    pending_approval_ids: ["question"],
    pending_elicitation_key: "question-only",
  };
  const child = {
    id: "child",
    status: "waiting",
    parent_session_id: "parent",
    updated_at: now,
    pending_approval_ids: [] as string[],
    pending_elicitation_key: "no-approval",
  };
  mocks.sessions = [
    parent,
    child,
    {
      id: "archived",
      status: "waiting",
      archived: true,
      updated_at: now,
      pending_elicitations_count: 1,
    },
  ];
  mocks.prompts = {
    parent: [question, approval("offered")],
    child: [approval("offered")],
    archived: [{ elicitation_id: "old", params: { message: "Archived question" } }],
  };
  renderBoard();
  fireEvent.click(await screen.findByRole("button", { name: "1 Waiting on me" }));
  const waiting = within(screen.getByRole("region", { name: "Waiting on me" }));
  expect(waiting.getByRole("link", { name: /Which branch/ })).toBeTruthy();
  expect(
    waiting.queryByRole("link", { name: /Approve the operation|Archived question/ }),
  ).toBeNull();

  parent.pending_approval_ids = ["question", "approval"];
  child.pending_approval_ids = ["approval"];
  parent.pending_elicitation_key = "question-and-approval";
  child.pending_elicitation_key = "approval-passed";
  mocks.prompts.parent = [question, approval("passed")];
  mocks.prompts.child = [approval("passed")];
  act(() => sockets[0].onmessage?.({ data: JSON.stringify({ type: "changed" }) }));
  expect(await waiting.findByRole("link", { name: /Approve the operation/ })).toHaveAttribute(
    "href",
    "/c/child?elicitation=approval",
  );
  expect(waiting.getAllByRole("link")).toHaveLength(2);
});
it("keeps blind+offered cards visible without continuous polling while hiding non-blind offered cards", async () => {
  enableBoard();
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", refresh: 15 }),
  );
  const now = Date.now() / 1000;
  const offeredTriage = (offerId: string) => ({
    offer_id: offerId,
    root_session_id: "parent",
    mode: "answer",
    state: "offered",
  });
  const parent: BoardSession = {
    id: "parent",
    title: "Parent session",
    status: "idle",
    updated_at: now,
    pending_approval_ids: [],
  };
  const blindFlag: BoardSession = {
    id: "child-blind-flag",
    title: "Blind flag child",
    status: "waiting",
    parent_session_id: "parent",
    updated_at: now,
    pending_approval_ids: ["e-blind-flag"],
    pending_elicitation_key: "k-blind-flag",
  };
  const blindSource: BoardSession = {
    id: "child-blind-source",
    title: "Blind source child",
    status: "waiting",
    parent_session_id: "parent",
    updated_at: now,
    pending_approval_ids: ["e-blind-src"],
    pending_elicitation_key: "k-blind-src",
  };
  const blindStatus: BoardSession = {
    id: "child-blind-status",
    title: "Blind status child",
    status: "waiting",
    parent_session_id: "parent",
    updated_at: now,
    pending_approval_ids: ["e-blind-sts"],
    pending_elicitation_key: "k-blind-sts",
  };
  const parentOwned: BoardSession = {
    id: "child-parent-owned",
    title: "Parent owned child",
    status: "waiting",
    parent_session_id: "parent",
    updated_at: now,
    pending_approval_ids: [],
    pending_elicitation_key: "k-parent-owned",
  };
  const staleOffered: BoardSession = {
    id: "child-stale-offered",
    title: "Stale non-blind offered",
    status: "waiting",
    parent_session_id: "parent",
    updated_at: now,
    pending_approval_ids: ["e-stale-off"],
    pending_elicitation_key: "k-stale-off",
  };
  mocks.sessions = [parent, blindFlag, blindSource, blindStatus, parentOwned, staleOffered];
  mocks.prompts = {
    "child-blind-flag": [
      {
        elicitation_id: "e-blind-flag",
        params: {
          message: "Blind flag prompt",
          approval_blind: true,
          approval_advice: { source: "blind", status: "blind" },
          triage: offeredTriage("o-flag"),
        },
      },
    ],
    "child-blind-source": [
      {
        elicitation_id: "e-blind-src",
        params: {
          message: "Blind source prompt",
          approval_advice: { source: "blind" },
          triage: offeredTriage("o-src"),
        },
      },
    ],
    "child-blind-status": [
      {
        elicitation_id: "e-blind-sts",
        params: {
          message: "Blind status prompt",
          approval_advice: { status: "blind" },
          triage: offeredTriage("o-sts"),
        },
      },
    ],
    "child-parent-owned": [
      {
        elicitation_id: "e-parent-owned",
        params: {
          message: "Hidden parent prompt",
          triage: offeredTriage("o-parent"),
        },
      },
    ],
    "child-stale-offered": [
      {
        elicitation_id: "e-stale-off",
        params: {
          message: "Hidden stale offered prompt",
          triage: offeredTriage("o-stale"),
        },
      },
    ],
  };
  mocks.promptRevisions = {
    "child-blind-flag": "k-blind-flag",
    "child-blind-source": "k-blind-src",
    "child-blind-status": "k-blind-sts",
    "child-parent-owned": "k-parent-owned",
    "child-stale-offered": "k-stale-off",
  };

  const promptReads = () =>
    mocks.fetch.mock.calls.filter(([path]) => String(path).includes("include_live_status=false"));

  renderBoard();
  await waitFor(() => expect(promptReads()).toHaveLength(4));
  await waitFor(() =>
    expect(clients.at(-1)!.isFetching({ queryKey: ["taskBoard", "prompts"] })).toBe(0),
  );

  const client = clients.at(-1)!;
  for (const row of [blindFlag, blindSource, blindStatus]) {
    const query = client.getQueryCache().find({
      queryKey: ["taskBoard", "prompts", row.id, row.pending_elicitation_key],
    });
    expect(query).toBeDefined();
    const refetchInterval = (query!.options as { refetchInterval?: (q: unknown) => number | false })
      .refetchInterval;
    expect(refetchInterval?.(query)).toBe(false);
  }

  const waitingButton = await screen.findByRole("button", { name: "3 Waiting on me" });
  fireEvent.click(waitingButton);
  const waiting = within(screen.getByRole("region", { name: "Waiting on me" }));
  expect(waiting.getByRole("link", { name: /Blind flag prompt/ })).toBeTruthy();
  expect(waiting.getByRole("link", { name: /Blind source prompt/ })).toBeTruthy();
  expect(waiting.getByRole("link", { name: /Blind status prompt/ })).toBeTruthy();
  expect(
    waiting.queryByRole("link", { name: /Hidden parent prompt|Hidden stale offered prompt/ }),
  ).toBeNull();
  expect(waiting.getAllByRole("link")).toHaveLength(3);

  const actionable = boardAttentionData.collectActionableSessionPrompts(
    [blindFlag, blindSource, blindStatus, parentOwned, staleOffered].map((row) => ({
      ...row,
      pending_elicitations: mocks.prompts[row.id] as Record<string, unknown>[],
    })),
  );
  expect(actionable.map((item) => item.id).sort()).toEqual([
    "e-blind-flag",
    "e-blind-src",
    "e-blind-sts",
  ]);
  for (const item of actionable) {
    expect(item.placeholder).toBe(false);
    expect(item.offeredTo).toBeUndefined();
  }
});
it("drops answered IDs, shows uncounted placeholders and retries mismatched revisions with refresh off", async () => {
  enableBoard();
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", refresh: 0 }),
  );
  const rows = Array.from({ length: 6 }, (_, index) => ({
    id: `session-${index}`,
    title: `Session ${index}`,
    status: "idle",
    updated_at: 10,
    pending_approval_ids: [`prompt-${index}`],
    pending_elicitation_key: "initial",
  }));
  const event = (id: string, message: string) => ({ elicitation_id: id, params: { message } });
  rows[0].pending_approval_ids.push("answered");
  mocks.sessions = rows;
  for (const [index, row] of rows.entries())
    mocks.prompts[row.id] = [event(`prompt-${index}`, `Question ${index}`)];
  mocks.prompts["session-0"].push(event("answered", "Answered card"));
  const promptReads = () =>
    mocks.fetch.mock.calls.filter(([path]) => path.includes("include_live_status=false"));
  const refresh = async () => {
    const reads = mocks.fetch.mock.calls.filter(([path]) =>
      path.startsWith("/v1/sessions?"),
    ).length;
    act(() => sockets[0].onmessage?.({ data: JSON.stringify({ type: "changed" }) }));
    await waitFor(() =>
      expect(
        mocks.fetch.mock.calls.filter(([path]) => path.startsWith("/v1/sessions?")).length,
      ).toBeGreaterThan(reads),
    );
    await waitFor(() =>
      expect(clients[0].isFetching({ queryKey: ["taskBoard", "sessions"] })).toBe(0),
    );
  };
  renderBoard();
  fireEvent.click(await screen.findByRole("button", { name: "7 Waiting on me" }));
  const waiting = within(screen.getByRole("region", { name: "Waiting on me" }));
  expect(waiting.getByRole("link", { name: /Answered card/ })).toBeTruthy();
  expect(promptReads()).toHaveLength(6);

  rows.forEach((row) => {
    row.updated_at += 1;
  });
  await refresh();
  expect(promptReads()).toHaveLength(6);

  rows[0].pending_elicitation_key = "revised";
  rows[0].pending_approval_ids = ["prompt-0", "new-prompt"];
  mocks.promptRevisions["session-0"] = "initial";
  await refresh();
  await waitFor(() => expect(promptReads()).toHaveLength(7));
  expect(await waiting.findAllByRole("link", { name: /Details loading.*Session 0/ })).toHaveLength(
    2,
  );
  expect(screen.getByRole("button", { name: "5 Waiting on me" })).toBeTruthy();
  expect(waiting.queryByRole("link", { name: /Answered card|Question 0/ })).toBeNull();

  mocks.promptRevisions["session-0"] = "revised";
  // A malformed snapshot can have a matching revision but still omit details.
  mocks.prompts["session-0"] = [
    event("prompt-0", "Updated question"),
    event("answered", "Answered card"),
  ];
  await refresh();
  expect(await waiting.findByRole("link", { name: /Updated question/ })).toBeTruthy();
  expect(promptReads()).toHaveLength(8);
  expect(waiting.queryByRole("link", { name: /Answered card/ })).toBeNull();
  expect(waiting.getByRole("link", { name: /Details loading.*Session 0/ })).toBeTruthy();
  expect(screen.getByRole("button", { name: "6 Waiting on me" })).toBeTruthy();
});
it("counts reply-needed sessions alongside cards and shows review tiers without counting them", async () => {
  enableBoard();
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", replyTier: true }),
  );
  mocks.sessions = [
    { id: "reply", title: "Request a decision", status: "idle", reply_state: "needs_reply" },
    { id: "done", title: "Delivered work", status: "idle", reply_state: "done_for_review" },
    { id: "unclear", title: "Unclear outcome", status: "idle", reply_state: "unknown" },
    { id: "worker", title: "Background work", status: "idle", reply_state: "background_running" },
    {
      id: "child-tier",
      title: "Child question",
      status: "idle",
      parent_session_id: "reply",
      reply_state: "needs_reply",
    },
    {
      id: "archived-tier",
      title: "Archived question",
      status: "idle",
      archived: true,
      reply_state: "needs_reply",
    },
    {
      id: "card",
      title: "Confirm the upload",
      status: "waiting",
      pending_approval_ids: ["upload"],
      pending_elicitation_key: "upload",
    },
  ];
  mocks.prompts.card = [{ elicitation_id: "upload", params: { message: "Approve the upload?" } }];
  mocks.promptRevisions.card = "upload";
  renderBoard();

  fireEvent.click(await screen.findByRole("button", { name: "2 Waiting on me" }));
  const waiting = within(screen.getByRole("region", { name: "Waiting on me" }));
  expect(waiting.getByRole("link", { name: /Approve the upload/ })).toHaveAttribute(
    "href",
    "/c/card?elicitation=upload",
  );
  expect(
    waiting.getByRole("link", {
      name: /Request a decision.*Waiting for your reply.*Go to request/,
    }),
  ).toHaveAttribute("href", "/c/reply");
  expect(
    waiting.getByRole("link", { name: /Delivered work.*Ready for your review/ }),
  ).toHaveAttribute("href", "/c/done");
  expect(
    waiting.getByRole("link", { name: /Unclear outcome.*Ready for your review/ }),
  ).toHaveAttribute("href", "/c/unclear");
  expect(
    waiting.queryByRole("link", { name: /Background work|Child question|Archived question/ }),
  ).toBeNull();
  const tree = within(await screen.findByRole("region", { name: "Sessions" }));
  expect(
    tree.getByRole("button", { name: "Session details: Request a decision" }),
  ).toHaveAccessibleDescription("Waiting for your reply");
  fireEvent.click(tree.getByRole("button", { name: /Online/ }));
  expect(
    tree.getByRole("button", { name: "Session details: Delivered work" }),
  ).toHaveAccessibleDescription("Ready for your review");
  expect(
    tree.getByRole("button", { name: "Session details: Unclear outcome" }),
  ).toHaveAccessibleDescription("Ready for your review");
  expect(tree.getByText("Child question")).toBeVisible();
  expect(tree.getByText("Background work")).toBeVisible();

  // A list refresh can clear the tier without changing a session's updated_at.
  delete mocks.sessions[0].reply_state;
  mocks.sessions[6].pending_approval_ids = [];
  act(() => sockets.at(-1)?.onmessage?.({ data: JSON.stringify({ type: "changed" }) }));
  await screen.findByRole("button", { name: "0 Waiting on me" });
  expect(waiting.getByRole("link", { name: /Delivered work/ })).toBeVisible();
  expect(waiting.queryByRole("link", { name: /Request a decision/ })).toBeNull();
  expect(
    tree.getByRole("button", { name: "Session details: Request a decision" }),
  ).not.toHaveAccessibleDescription("Waiting for your reply");
});

it("updates both reply tiers when the preference goes off, on and off in one mount", async () => {
  enableBoard();
  mocks.sessions = [
    { id: "reply", title: "Request a decision", status: "idle", reply_state: "needs_reply" },
    { id: "done", title: "Delivered work", status: "idle", reply_state: "done_for_review" },
  ];
  renderBoard();

  const tree = within(await screen.findByRole("region", { name: "Sessions" }));
  fireEvent.click(tree.getByRole("button", { name: /Online/ }));
  const replyRow = await tree.findByRole("button", { name: "Session details: Request a decision" });
  const doneRow = tree.getByRole("button", { name: "Session details: Delivered work" });
  fireEvent.click(screen.getByRole("button", { name: "0 Waiting on me" }));
  expect(
    within(screen.getByRole("region", { name: "Waiting on me" })).queryByRole("link"),
  ).toBeNull();
  expect(replyRow).not.toHaveAccessibleDescription("Waiting for your reply");
  expect(doneRow).not.toHaveAccessibleDescription("Ready for your review");
  const waiting = within(screen.getByRole("region", { name: "Waiting on me" }));
  const setReplyTier = (replyTier: boolean) =>
    act(() => {
      localStorage.setItem(
        BOARD_PREFERENCES_KEY,
        JSON.stringify({ defaultView: "sessions", replyTier }),
      );
      window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
    });

  setReplyTier(true);
  expect(screen.getByRole("button", { name: "1 Waiting on me" })).toBeVisible();
  expect(waiting.getByRole("link", { name: /Request a decision/ })).toBeVisible();
  expect(waiting.getByRole("link", { name: /Delivered work/ })).toBeVisible();
  expect(replyRow).toHaveAccessibleDescription("Waiting for your reply");
  expect(doneRow).toHaveAccessibleDescription("Ready for your review");

  setReplyTier(false);
  expect(screen.getByRole("button", { name: "0 Waiting on me" })).toBeVisible();
  expect(waiting.queryByRole("link")).toBeNull();
  expect(replyRow).not.toHaveAccessibleDescription("Waiting for your reply");
  expect(doneRow).not.toHaveAccessibleDescription("Ready for your review");
});

it("holds both views on the running frame after an equal-timestamp list read and detail hydrate", async () => {
  enableBoard();
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", replyTier: true }),
  );
  const updated_at = Math.floor(Date.now() / 1000);
  const idle: BoardSession = {
    id: "reply",
    title: "Request a decision",
    status: "idle",
    reply_state: "needs_reply",
    updated_at,
  };
  mocks.sessions = [idle];
  renderBoard();
  fireEvent.click(await screen.findByRole("button", { name: "1 Waiting on me" }));
  const waiting = within(screen.getByRole("region", { name: "Waiting on me" }));
  const treeRow = await screen.findByRole("button", {
    name: "Session details: Request a decision",
  });
  expect(treeRow).toHaveAccessibleDescription("Waiting for your reply");
  const client = clients.at(-1)!;
  act(() =>
    client.setQueryData(
      boardSessionDetailKey(idle.id, JSON.stringify([mocks.server, "/", mocks.viewer])),
      idle,
    ),
  );
  const fetch = mocks.fetch.getMockImplementation()!;
  const heldRead = holdListResponse();
  const readStarted = vi.fn(() => heldRead.promise);
  mocks.fetch.mockImplementation((path: string) =>
    path.startsWith("/v1/sessions?") && !path.includes("archived_only")
      ? readStarted()
      : fetch(path),
  );

  const listKey = ["taskBoard", "sessions"];
  const pending = client.refetchQueries({ queryKey: listKey });
  await waitFor(() => expect(readStarted).toHaveBeenCalledTimes(1));
  // Keep the in-flight read so TanStack Query actually publishes its response.
  const invalidate = client.invalidateQueries.bind(client);
  vi.spyOn(client, "invalidateQueries").mockImplementationOnce((filters) =>
    invalidate(filters, { cancelRefetch: false }),
  );
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({
        type: "changed",
        items: [{ id: idle.id, status: "running", reply_state: null, updated_at }],
      }),
    }),
  );
  await screen.findByRole("button", { name: "0 Waiting on me" });
  expect(waiting.queryByRole("link", { name: /Request a decision/ })).toBeNull();
  expect(treeRow).not.toHaveAccessibleDescription("Waiting for your reply");

  await act(async () => {
    heldRead.resolve(
      Response.json({
        data: [idle, { id: "listed", title: "Newly listed session", status: "idle" }],
        has_more: false,
      }),
    );
    await pending;
  });
  const sessionsRegion = screen.getByRole("region", { name: "Sessions" });
  fireEvent.click(within(sessionsRegion).getByRole("button", { name: /Online/ }));
  expect(
    await screen.findByRole("button", { name: "Session details: Newly listed session" }),
  ).toBeVisible();
  expect(screen.getByRole("button", { name: "0 Waiting on me" })).toBeVisible();
  expect(treeRow).toHaveClass("state-running");
  expect(treeRow).not.toHaveAccessibleDescription("Waiting for your reply");

  mocks.fetch.mockImplementation(fetch);
  mocks.sessions = [{ id: idle.id, title: idle.title, status: "idle", updated_at: updated_at + 1 }];
  await act(() => client.invalidateQueries({ queryKey: ["taskBoard", "sessions"] }));
  expect(screen.getByRole("button", { name: "0 Waiting on me" })).toBeVisible();
  expect(treeRow).not.toHaveAccessibleDescription("Waiting for your reply");

  mocks.sessions[0].reply_state = "done_for_review";
  await act(() => client.invalidateQueries({ queryKey: ["taskBoard", "sessions"] }));
  expect(
    await waiting.findByRole("link", { name: /Request a decision.*Ready for your review/ }),
  ).toBeVisible();
  expect(treeRow).toHaveAccessibleDescription("Ready for your review");
});

it("keeps a newer list row when a delayed frame carries an older reply tier", async () => {
  enableBoard();
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", replyTier: true }),
  );
  const row: BoardSession = {
    id: "reply",
    title: "Request a decision",
    status: "running",
    updated_at: Math.floor(Date.now() / 1000),
  };
  mocks.sessions = [row];
  renderBoard();
  const treeRow = await screen.findByRole("button", {
    name: "Session details: Request a decision",
  });
  const heldRead = holdListResponse();
  const fetch = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation((path: string) =>
    path.startsWith("/v1/sessions?") && !path.includes("archived_only")
      ? heldRead.promise
      : fetch(path),
  );

  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({
        type: "changed",
        items: [
          { ...row, updated_at: row.updated_at! - 1, status: "idle", reply_state: "needs_reply" },
        ],
      }),
    }),
  );
  expect(screen.getByRole("button", { name: "0 Waiting on me" })).toBeVisible();
  expect(treeRow).toHaveClass("state-running");
  expect(treeRow).not.toHaveAccessibleDescription("Waiting for your reply");
  heldRead.resolve(Response.json({ data: [row], has_more: false }));
});

it("suppresses a removed session tier until the active list reconciles and ignores unlisted frame IDs", async () => {
  enableBoard();
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", replyTier: true }),
  );
  const updated_at = Math.floor(Date.now() / 1000);
  const reply: BoardSession = {
    id: "reply",
    title: "Removed reply",
    status: "idle",
    reply_state: "needs_reply",
    updated_at,
  };
  const discovered = { ...reply, id: "discovered", title: "Discovered reply" };
  mocks.sessions = [reply];
  renderBoard();
  const sessionsRegion = await screen.findByRole("region", { name: "Sessions" });
  fireEvent.click(within(sessionsRegion).getByRole("button", { name: /Online/ }));
  const treeRow = await screen.findByRole("button", { name: "Session details: Removed reply" });
  expect(treeRow).toHaveAccessibleDescription("Waiting for your reply");
  const heldRead = holdListResponse();
  const fetch = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation((path: string) =>
    path.startsWith("/v1/sessions?") && !path.includes("archived_only")
      ? heldRead.promise.then((response) => response.clone())
      : fetch(path),
  );
  const emit = (frame: object) =>
    act(() => sockets.at(-1)?.onmessage?.({ data: JSON.stringify(frame) }));
  emit({ type: "changed", items: [{ ...reply, reply_state: "done_for_review" }] });
  expect(treeRow).toHaveAccessibleDescription("Ready for your review");
  emit({
    type: "changed",
    items: [{ ...discovered, updated_at: updated_at + 1, status: "running", reply_state: null }],
  });
  emit({ type: "removed", ids: [reply.id] });
  expect(screen.getByRole("button", { name: "0 Waiting on me" })).toBeVisible();
  expect(treeRow).not.toHaveAccessibleDescription("Ready for your review");
  expect(treeRow).not.toHaveAccessibleDescription("Waiting for your reply");

  mocks.fetch.mockImplementation(fetch);
  mocks.sessions = [discovered];
  await act(async () => heldRead.resolve(Response.json({ data: [discovered], has_more: false })));
  fireEvent.click(await screen.findByRole("button", { name: "1 Waiting on me" }));
  expect(screen.queryByRole("button", { name: "Session details: Removed reply" })).toBeNull();
  expect(
    await screen.findByRole("button", { name: "Session details: Discovered reply" }),
  ).toHaveAccessibleDescription("Waiting for your reply");
  expect(
    within(screen.getByRole("region", { name: "Waiting on me" })).getByRole("link", {
      name: /Discovered reply/,
    }),
  ).toBeVisible();
});

it.each([null, undefined])(
  "uses native parentage with parent %s for the tree and band",
  async (parent_session_id) => {
    enableBoard();
    localStorage.setItem(
      BOARD_PREFERENCES_KEY,
      JSON.stringify({ defaultView: "sessions", replyTier: true }),
    );
    mocks.sessions = [
      { id: "parent", title: "Former parent", status: "idle" },
      {
        id: "reply",
        title: "Native root",
        status: "idle",
        reply_state: "needs_reply",
        parent_session_id,
      },
    ];
    report([
      {
        uid: "source-task",
        "omnigent.ai:source": "tracker",
        "omnigent.ai:sourceDisplay": {
          version: 1,
          sessions: [
            {
              id: "reply",
              task: { source: "tracker", uid: "source-task" },
              role: "child",
              parentId: "parent",
              agentId: "codex",
              title: "Native root",
              label: "Native root",
              status: "idle",
              createdAt: "2026-11-01T00:00:00Z",
              lastActivityAt: "2026-11-01T00:00:00Z",
            },
          ],
        },
      },
    ]);
    renderBoard();

    fireEvent.click(await screen.findByRole("button", { name: "1 Waiting on me" }));
    const row = await screen.findByRole("button", { name: "Session details: Native root" });
    expect(row).toHaveClass("root");
    expect(row).toHaveAccessibleDescription("Waiting for your reply");
    const waiting = within(screen.getByRole("region", { name: "Waiting on me" }));
    expect(waiting.getByText("Parent session", { exact: true })).toBeVisible();
    expect(waiting.queryByText("Sub-agent session")).toBeNull();
  },
);

it("offers new continuation unless a linked reply session is confirmed live", async () => {
  enableBoard();
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", replyTier: true }),
  );
  const reply: BoardSession = {
    id: "reply",
    title: "Reply request",
    status: "idle",
    reply_state: "needs_reply",
  };
  const backup = { id: "backup", title: "Backup session", status: "idle" };
  mocks.sessions = [reply, backup];
  report([
    {
      uid: "resume-task",
      title: "Resume work",
      progress: "in-process",
      "omnigent.ai:source": "tracker",
      "omnigent.ai:workedBy": [reply, backup].map(({ id }) => ({
        session: id,
        from: "2026-11-01T00:00:00Z",
      })),
      "omnigent.ai:actions": [
        { kind: "new-session", label: "Resume", prompt: "Resume using the last result" },
      ],
    },
  ]);
  const oldPath = window.location.pathname;
  window.history.replaceState({}, "", "/task-board");
  try {
    renderBoard();
    fireEvent.click(await screen.findByRole("button", { name: "1 Waiting on me" }));
    const waiting = within(screen.getByRole("region", { name: "Waiting on me" }));
    expect(waiting.getByRole("link", { name: /Reply request/ })).toHaveAttribute(
      "href",
      "/c/reply",
    );
    expect(await waiting.findByRole("button", { name: "Resume in a new session" })).toBeVisible();
    const emit = (type: string, items: BoardSession[]) =>
      act(() =>
        sockets.at(-1)?.onmessage?.({
          data: JSON.stringify({ type, items }),
        }),
      );
    emit(
      "snapshot",
      [reply, backup].map((session) => ({ ...session, runner_online: false })),
    );
    expect(await waiting.findByRole("button", { name: "Resume in a new session" })).toBeVisible();
    expect(waiting.queryByRole("link", { name: /Go to request/ })).toBeNull();
    emit("changed", [{ ...backup, runner_online: true }]);
    expect(
      await waiting.findByRole("link", { name: "Open session: Backup session" }),
    ).toHaveAttribute("href", "/c/backup");
    expect(waiting.queryByRole("button", { name: "Resume in a new session" })).toBeNull();
  } finally {
    window.history.replaceState({}, "", oldPath);
  }
});

it("keeps native sessions usable with no source and retries a failed source read", async () => {
  enableBoard();
  mocks.tasks.mockResolvedValue(Response.json({}, { status: 503 }));
  renderBoard();
  expect(await screen.findByRole("region", { name: "Sessions" })).toBeTruthy();
  const error = await screen.findByRole("alert");
  report([]);
  fireEvent.click(within(error).getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  fireEvent.click(screen.getByRole("radio", { name: "Tasks" }));
  expect(await screen.findByRole("heading", { name: "No tasks yet" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "Manage task sources in Settings" })).toBeTruthy();
});
it("stores the display switch in the existing navigation namespace", async () => {
  render(<TaskBoardSettings />);
  const toggle = screen.getByRole("switch", { name: "Show Task board" });
  expect(toggle.getAttribute("aria-checked")).toBe("true");
  fireEvent.click(toggle);
  await waitFor(() =>
    expect(JSON.parse(localStorage.getItem(SESSION_NAVIGATION_STORAGE_KEY)!)).toMatchObject({
      showTaskBoard: false,
    }),
  );
  fireEvent.click(toggle);
  await waitFor(() => expect(localStorage.getItem(SESSION_NAVIGATION_STORAGE_KEY)).toBeNull());
});

describe("translation catalogue", () => {
  it("uses English plural rules and interpolates exact counts", () => {
    const { t } = createTaskBoardText();
    expect(t("board.tasks", { count: 1 })).toBe("1 task");
    expect(t("board.tasks", { count: 2 })).toBe("2 tasks");
    expect(t("issue.missing_property", { path: "uid" })).toBe(
      "A required property is missing: uid",
    );
  });
  it("takes a partial pack per key and formats through its locale", () => {
    const text = createTaskBoardText({
      _meta: { locale: "zh-CN" },
      "board.title": "任务看板",
      "board.tasks_other": "{{count}} 项任务",
    });
    expect(text.t("board.title")).toBe("任务看板");
    expect(text.t("board.tasks", { count: 1 })).toBe("1 项任务");
    expect(text.t("board.empty")).toBe("No tasks yet");
    expect(
      text.formatDate(new Date("2026-11-06T00:00:00Z"), {
        timeZone: "UTC",
        year: "numeric",
        month: "long",
        day: "numeric",
      }),
    ).toBe("2026年11月6日");
    expect(text.formatNumber(1234)).toBe("1,234");
    expect(() => createTaskBoardText({ "removed.key": "stale" })).toThrow(
      "Unknown task board translation key",
    );
  });
});

it("reveals a related task in the side panel and restores its opening row on close", async () => {
  enableBoard();
  const fixture = taskBoardFixture();
  const origin = fixture.tasks[1];
  origin["omnigent.ai:sourceDisplay"] = {
    version: 1,
    sessions: [
      {
        id: "source-session",
        task: { source: origin["omnigent.ai:source"], uid: origin.uid },
        role: "root",
        agentId: "pi",
        label: "Example worker",
        title: "Example worker",
        status: "running",
        createdAt: new Date().toISOString(),
        lastActivityAt: new Date().toISOString(),
      },
    ],
  };
  report(fixture.tasks, fixture.sources);
  renderBoard();
  const row = await screen.findByRole("button", { name: "Session details: Example worker" });
  fireEvent.click(row);
  const sessionPanel = await screen.findByRole("region", {
    name: "Session details: Example worker",
  });
  fireEvent.click(within(sessionPanel).getByRole("button", { name: /Choose the retry budget/ }));
  const original = await screen.findByRole("region", { name: "Details: Choose the retry budget" });
  fireEvent.click(within(original).getByRole("button", { name: /ENG-123/ }));
  const target = await screen.findByRole("region", {
    name: "Details: Recover interrupted uploads",
  });
  expect(screen.getByRole("complementary", { name: "Selected item details" })).toContainElement(
    target,
  );
  expect(screen.queryByRole("region", { name: "Details: Choose the retry budget" })).toBeNull();
  fireEvent.click(within(target).getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("region", { name: "Details: Recover interrupted uploads" })).toBeNull();
  expect(document.activeElement).toBe(row);
});

it("steps through the visible session rows with j and k", async () => {
  enableBoard();
  mocks.sessions = [
    { id: "first", title: "First", status: "running" },
    { id: "second", title: "Second", status: "running" },
  ];
  renderBoard();
  fireEvent.click(await screen.findByRole("button", { name: "Session details: First" }));
  const panel = screen.getByRole("complementary", { name: "Selected item details" });
  expect(within(panel).getByRole("region", { name: "Session details: First" })).toBeTruthy();
  fireEvent.keyDown(window, { key: "j" });
  expect(within(panel).getByRole("region", { name: "Session details: Second" })).toBeTruthy();
  fireEvent.keyDown(window, { key: "k" });
  expect(within(panel).getByRole("region", { name: "Session details: First" })).toBeTruthy();
});

it("defaults to Overview with one task request and opens Timeline as a board tab", async () => {
  localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: true }));
  renderBoard();
  const overview = await screen.findByRole("region", { name: "Overview" });
  expect(overview).toBeVisible();
  const taskCalls = mocks.tasks.mock.calls.map(([path]) => String(path));
  const today = new Date();
  const midnight = new Date(today.getFullYear(), today.getMonth(), today.getDate()).toISOString();
  expect(taskCalls).toEqual([`/v1/me/tasks/overview?${new URLSearchParams({ since: midnight })}`]);

  fireEvent.click(within(overview).getByRole("button", { name: "Expand" }));
  const tlPage = await screen.findByRole("region", { name: "Timeline · All projects" });
  expect(tlPage).toBeVisible();

  expect(screen.getByRole("radio", { name: "Timeline" })).toBeChecked();
  fireEvent.click(screen.getByRole("radio", { name: "Overview" }));
  expect(await screen.findByRole("region", { name: "Overview" })).toBeVisible();
});

it("opens the child count as a readable project list in the side panel and returns from a child", async () => {
  enableBoard("timeline");
  const updated = new Date(Date.now() - 3600000).toISOString();
  const root = "0123456789abcdef0123456789abcdef";
  const parent = {
    uid: "parent",
    title: "Publish report",
    "omnigent.ai:source": "tracker",
    updated,
  };
  const children = Array.from({ length: 9 }, (_, index) => ({
    uid: `item-${index}@${root}`,
    title: `Review totals ${index}`,
    updated,
    "omnigent.ai:source": "tracker",
    "omnigent.ai:group": { id: "team-" + (index % 3) },
    relatedTo: { parent: { relation: { parent: true } } },
  }));
  function HistoryControls() {
    const navigate = useNavigate();
    return (
      <button type="button" onClick={() => navigate(1)}>
        Browser forward
      </button>
    );
  }
  const nextParent = {
    ...parent,
    uid: "second",
    title: "Follow up",
    "omnigent.ai:group": { id: "follow-up" },
  };
  const other = children.slice(0, 8).map((task, index) => ({
    ...task,
    uid: "other-" + index,
    title: "Follow-up " + index,
    relatedTo: { second: { relation: { parent: true } } },
  }));
  report([parent, ...children, nextParent, ...other]);
  renderBoard(<HistoryControls />);
  const badge = await screen.findByRole("button", { name: "9 child tasks" });
  fireEvent.click(badge);
  const list = await screen.findByRole("region", { name: "Child tasks" });
  expect(list.innerHTML).not.toContain(root);
  const panel = screen.getByRole("complementary", { name: "Selected item details" });
  expect(panel).toContainElement(list);
  expect(list.querySelectorAll("ul")).toHaveLength(1);
  expect(list.querySelectorAll("time")).toHaveLength(9);
  expect(within(list).getByText("Example tracker")).toBeVisible();
  const scroll = panel.querySelector(".tb-side-panel-body")!;
  scroll.scrollTop = 185;
  fireEvent.click(within(list).getByRole("button", { name: /Review totals 7/ }));
  expect(
    await within(panel).findByRole("region", { name: "Details: Review totals 7" }),
  ).toBeVisible();
  fireEvent.click(within(panel).getByRole("button", { name: "Back in details" }));
  expect(await within(panel).findByRole("region", { name: "Child tasks" })).toBeVisible();
  expect(within(panel).getByRole("button", { name: /Review totals 7/ })).toHaveFocus();
  expect(panel.querySelector(".tb-side-panel-body")?.scrollTop).toBe(185);
  const forward = screen.getByRole("button", { name: "Browser forward" });
  fireEvent.click(forward);
  await within(panel).findByRole("region", { name: "Details: Review totals 7" });
  fireEvent.click(within(panel).getByRole("button", { name: "Back in details" }));
  expect(await within(panel).findByRole("button", { name: /Review totals 7/ })).toHaveFocus();
  expect(panel.querySelector(".tb-side-panel-body")?.scrollTop).toBe(185);
  fireEvent.click(forward);
  await within(panel).findByRole("region", { name: "Details: Review totals 7" });
  const second = screen.getByRole("button", { name: "8 child tasks" });
  fireEvent.click(second);
  const secondList = await screen.findByRole("region", { name: "Child tasks" });
  expect(within(secondList).getByRole("button", { name: /Follow-up 3/ })).toBeVisible();
  fireEvent.click(forward);
  expect(within(secondList).getByRole("button", { name: /Follow-up 3/ })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Close details panel" }));
  await waitFor(() => expect(second).toHaveFocus());
});

it("follows a connected task through the current card and keeps the selected time window", async () => {
  enableBoard("timeline");
  const now = Date.now();
  const tasks: BoardTask[] = [
    {
      uid: "parent",
      title: "Publish report",
      "omnigent.ai:source": "tracker",
      "omnigent.ai:group": { id: "main" },
      updated: new Date(now - 3600000).toISOString(),
      progress: "completed",
      progressUpdated: new Date(now - 3600000).toISOString(),
    },
    {
      uid: "child",
      title: "Review totals",
      "omnigent.ai:source": "tracker",
      "omnigent.ai:group": { id: "review" },
      updated: new Date(now - 1800000).toISOString(),
      relatedTo: { parent: { relation: { parent: true } } },
    },
  ];
  report(tasks);
  renderBoard();
  const map = await screen.findByRole("region", { name: "Task route map" });
  await within(map).findByTitle("Review totals");
  expect(map.querySelectorAll(".rt-connection")).toHaveLength(1);
  fireEvent.click(within(map).getByRole("button", { name: "Zoom in" }));
  const station = await within(map).findByTitle("Review totals");
  fireEvent.click(station);
  const dialog = await screen.findByRole("complementary", { name: "Selected item details" });
  expect(
    await within(dialog).findByRole("region", { name: "Details: Review totals" }),
  ).toBeVisible();
  tasks.unshift({
    uid: "earlier",
    title: "Earlier review",
    "omnigent.ai:source": "tracker",
    "omnigent.ai:group": { id: "review" },
    updated: new Date(now - 5 * 3600000).toISOString(),
  });
  await act(async () => {
    await clients.at(-1)!.invalidateQueries({ queryKey: ["taskBoard"] });
  });
  await within(map).findByTitle("Earlier review");
  expect(within(map).getByTitle("Review totals")).toBe(station);
  fireEvent.click(within(dialog).getByRole("button", { name: "Close details panel" }));
  await waitFor(() => expect(station).toHaveFocus());
  expect(within(map).getByRole("button", { name: "12h" })).toHaveAttribute("aria-pressed", "true");
  const edge = map.querySelector<SVGPathElement>(".rt-edge-hit")!;
  fireEvent.click(edge);
  const connection = await screen.findByRole("dialog", { name: "About this connection" });
  expect(connection).toHaveTextContent("Publish report");
  expect(connection).not.toHaveTextContent("waiting for");
  expect(map.querySelector(".rt-panel")).toBeNull();
  fireEvent.click(within(connection).getByRole("button", { name: /Review totals/ }));
  const reopened = await screen.findByRole("complementary", { name: "Selected item details" });
  expect(
    await within(reopened).findByRole("region", { name: "Details: Review totals" }),
  ).toBeVisible();
  tasks.shift();
  await act(async () => {
    await clients.at(-1)!.invalidateQueries({ queryKey: ["taskBoard", "routeTasks"] });
  });
  await waitFor(() => expect(within(map).queryByTitle("Earlier review")).toBeNull());
  fireEvent.click(within(reopened).getByRole("button", { name: "Close details panel" }));
  await waitFor(() => expect(station).toHaveFocus());
});

it("offers a retry instead of an empty timeline for incomplete source snapshots", async () => {
  enableBoard("timeline");
  report(
    [],
    [
      {
        id: "tracker",
        name: "Tracker",
        source: null,
        snapshot: { id: null, sourceGeneration: "generation", phase: "staging", asOf: null },
      },
    ],
  );
  renderBoard();
  const map = await screen.findByRole("region", { name: "Task route map" });
  expect(await within(map).findByRole("button", { name: "Try again" })).toBeVisible();
  expect(within(map).queryByText("No tasks in this time window.")).toBeNull();
});

it("opens the same stopped list from the Overview and the header on another tab", async () => {
  enableBoard("overview");
  const stopped: BoardSession = {
    id: "stopped-session",
    title: "Stopped session",
    status: "failed",
    liveness: "failed",
    last_message_preview: "Review could not finish",
  };
  mocks.sessions = [
    ...Array.from({ length: 52 }, (_, i): BoardSession => ({
      id: "past-" + i,
      title: "Past " + i,
      status: "idle",
      liveness: "stopped",
    })),
    {
      id: "mirror",
      title: "Internal mirror",
      status: "failed",
      liveness: "failed",
      labels: { "omnigent.wrapper": "codex-native-ui-subagent" },
    },
  ];
  mocks.tasks.mockImplementation(async () =>
    Response.json({
      ...emptyOverviewPayload(),
      sessions: {
        stopped: 54,
        failed: 1,
        moving: { running: 0, background: 0, timer: 0, stuck: 0 },
        by_project: [],
      },
    }),
  );
  const original = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation((path: string, ...args: unknown[]) =>
    path.startsWith("/v1/me/sessions?liveness=stopped")
      ? Promise.resolve(
          Response.json({
            items: [stopped, { ...stopped, id: "child", parent_session_id: stopped.id }],
            next_cursor: null,
          }),
        )
      : original(path, ...args),
  );
  renderBoard();
  const overview = await screen.findByRole("region", { name: "Overview" });
  expect(screen.queryByRole("button", { name: "Stopped 1" })).toBeNull();
  const progress = within(overview).getByTestId("overview-project-progress");
  const filterGroup = within(progress).getByRole("group", { name: "Project progress filter" });
  expect(within(filterGroup).getAllByRole("button")).toHaveLength(4);
  fireEvent.click(await within(filterGroup).findByRole("button", { name: /^Stopped · 1/ }));
  expect(await within(progress).findByRole("button", { name: /^Stopped session/ })).toBeVisible();
  expect(
    mocks.fetch.mock.calls.some(([path]) => String(path).includes("top_level_only=true")),
  ).toBe(true);
  const query = clients
    .at(-1)!
    .getQueryCache()
    .find({ queryKey: ["taskBoard", "stoppedSessions"], exact: false });
  expect(query?.getObserversCount()).toBe(1);
  expect(query?.options).not.toHaveProperty("refetchInterval", expect.any(Number));
  expect(within(progress).queryByText("Internal mirror")).toBeNull();
  expect(within(progress).queryByText("Past 0")).toBeNull();

  fireEvent.click(screen.getByRole("radio", { name: "History" }));
  fireEvent.click(screen.getByRole("button", { name: "Stopped 1" }));
  const panel = screen.getByRole("complementary", { name: "Selected item details" });
  expect(await within(panel).findByRole("button", { name: /^Stopped session/ })).toBeVisible();
  fireEvent.click(within(panel).getByRole("button", { name: /^Stopped session/ }));
  expect(await within(panel).findByText("What determines this status")).toBeVisible();
  fireEvent.click(within(panel).getByRole("button", { name: "Back in details" }));
  expect(await within(panel).findByRole("button", { name: /^Stopped session/ })).toBeVisible();
});

it("opens only the archived keyset on demand and shows its read-only card", async () => {
  enableBoard("sessions");
  const moving: BoardSession = {
    id: "moving",
    title: "Moving turn",
    status: "running",
    liveness: "running",
  };
  const archived: BoardSession = {
    id: "archived",
    title: "Archived record",
    archived: true,
    status: "idle",
    archived_at: Math.floor(Date.now() / 1000),
    liveness: "archived",
  };
  mocks.sessions = [moving, archived];
  mocks.tasks.mockImplementation(async () =>
    Response.json({
      ...emptyOverviewPayload(),
      sessions: {
        stopped: 0,
        failed: 0,
        moving: { running: 1, background: 0, timer: 0, stuck: 0 },
        by_project: [],
      },
    }),
  );
  renderBoard();
  const scope = await screen.findByRole("group", { name: "Session scope" });
  expect(await within(scope).findByRole("button", { name: /^Moving/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  expect(mocks.fetch.mock.calls.some(([path]) => String(path).includes("archived_only"))).toBe(
    false,
  );
  fireEvent.click(within(scope).getByRole("button", { name: /^All/ }));
  expect(screen.queryByRole("button", { name: "Session details: Archived record" })).toBeNull();
  fireEvent.click(within(scope).getByRole("button", { name: "Archived" }));
  expect(screen.queryByRole("combobox", { name: "Sort sessions" })).toBeNull();
  fireEvent.click(await screen.findByRole("button", { name: "Session details: Archived record" }));
  const panel = screen.getByRole("complementary", { name: "Selected item details" });
  expect(await within(panel).findByText("Archived session · read-only history")).toBeVisible();
  expect(within(panel).getByRole("link", { name: "Open record" })).toHaveAttribute(
    "href",
    "/archive/archived",
  );
  expect(
    mocks.fetch.mock.calls.some(([path]) => {
      const params = new URL(String(path), "https://example.test").searchParams;
      return (
        params.get("archived_only") === "true" &&
        params.get("visibility") === "archived" &&
        params.get("limit") === "20" &&
        params.get("sort_by") === "archived_at"
      );
    }),
  ).toBe(true);
});

it("restores the Sessions filter after another tab is opened", async () => {
  enableBoard("sessions");
  mocks.sessions = [{ id: "first", title: "First runner", status: "running" }];
  renderBoard();
  const search = await screen.findByRole("searchbox", { name: "Search sessions" });
  fireEvent.change(search, { target: { value: "runner" } });
  fireEvent.click(screen.getByRole("radio", { name: "History" }));
  expect(await screen.findByRole("radio", { name: "Query" })).toBeChecked();
  fireEvent.click(screen.getByRole("radio", { name: "Sessions" }));
  expect(await screen.findByRole("searchbox", { name: "Search sessions" })).toHaveValue("runner");
});

it("restores the tab filter and scroll after Back from a real session route", async () => {
  enableBoard("sessions");
  mocks.sessions = [{ id: "first", title: "First runner", status: "running" }];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  function SessionRoute() {
    const navigate = useNavigate();
    return (
      <button type="button" onClick={() => navigate(-1)}>
        Return to task board
      </button>
    );
  }
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/task-board"]}>
        <Routes>
          <Route
            path="/task-board"
            element={
              <>
                <Link to="/c/first">Open test session</Link>
                <TaskBoardRoute />
              </>
            }
          />
          <Route path="/c/:id" element={<SessionRoute />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.change(await screen.findByRole("searchbox", { name: "Search sessions" }), {
    target: { value: "runner" },
  });
  fireEvent.scroll(screen.getByTestId("task-board-scroll"), { target: { scrollTop: 120 } });
  fireEvent.click(screen.getByRole("link", { name: "Open test session" }));
  expect(screen.queryByRole("searchbox", { name: "Search sessions" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Return to task board" }));
  expect(await screen.findByRole("searchbox", { name: "Search sessions" })).toHaveValue("runner");
  expect(screen.getByTestId("task-board-scroll").scrollTop).toBe(120);
});

it("keeps a user's new scroll position when a short returned tab grows later", async () => {
  enableBoard("sessions");
  mocks.sessions = [{ id: "first", title: "First runner", status: "running" }];
  let room = 200;
  const offsets = new WeakMap<HTMLElement, number>();
  const observers = new Set<() => void>();
  function TestResizeObserver(callback: () => void) {
    return {
      observe: () => observers.add(callback),
      disconnect: () => observers.delete(callback),
    };
  }
  const height = vi
    .spyOn(HTMLElement.prototype, "scrollHeight", "get")
    .mockImplementation(() => room);
  const top = Object.getOwnPropertyDescriptor(Element.prototype, "scrollTop")!;
  Object.defineProperty(Element.prototype, "scrollTop", {
    configurable: true,
    get(this: HTMLElement) {
      return offsets.get(this) ?? 0;
    },
    set(this: HTMLElement, value: number) {
      offsets.set(this, Math.min(value, room));
    },
  });
  const originalObserver = globalThis.ResizeObserver;
  globalThis.ResizeObserver = TestResizeObserver as unknown as typeof ResizeObserver;
  onTestFinished(() => {
    height.mockRestore();
    Object.defineProperty(Element.prototype, "scrollTop", top);
    globalThis.ResizeObserver = originalObserver;
  });

  renderBoard();
  await screen.findByRole("searchbox", { name: "Search sessions" });
  const scroll = screen.getByTestId("task-board-scroll");
  const clickTab = (name: string) => fireEvent.click(screen.getByRole("radio", { name }));
  fireEvent.scroll(scroll, { target: { scrollTop: 120 } });
  clickTab("History");
  room = 60;
  clickTab("Sessions");
  expect(scroll.scrollTop).toBe(60);
  fireEvent.scroll(scroll, { target: { scrollTop: 20 } });
  room = 200;
  act(() => {
    for (const callback of observers) callback();
  });
  expect(scroll.scrollTop).toBe(20);
  clickTab("History");
  clickTab("Sessions");
  expect(scroll.scrollTop).toBe(20);
});

it("lists Timeline series whose last task closed today", async () => {
  enableBoard("timeline");
  const payload = emptyOverviewPayload();
  const project = "finished-project";
  const group = "released";
  mocks.tasks.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.test");
    if (url.pathname.endsWith("/overview")) {
      return Response.json({
        ...payload,
        project: url.searchParams.get("project"),
        timeline: {
          ...payload.timeline,
          closedScopes: [{ projectKey: project, groupId: group, name: "Released" }],
        },
        projects: [{ key: project, name: "Finished project", done24: 1 }],
      });
    }
    return Response.json({ projects: [] });
  });
  renderBoard();
  const choice = await screen.findByRole("option", { name: "Finished project" });
  expect(choice).toHaveValue(project);
  fireEvent.change(screen.getByRole("combobox", { name: "Timeline project" }), {
    target: { value: project },
  });
  const series = await screen.findByRole("option", { name: "Released" });
  expect(series).toHaveValue(`series:${group}`);
  fireEvent.change(screen.getByRole("combobox", { name: "Timeline series" }), {
    target: { value: `series:${group}` },
  });
  await waitFor(() =>
    expect(mocks.tasks).toHaveBeenCalledWith(
      `/v1/me/tasks/overview?project=${project}&group=${group}`,
    ),
  );
});

it("loads Overview and Timeline for a resolved anonymous viewer", async () => {
  enableBoard("overview");
  mocks.viewer = null;
  const payload = emptyOverviewPayload();
  mocks.tasks.mockImplementation(async (path: string) => {
    if (path.startsWith("/v1/me/tasks/overview")) return Response.json(payload);
    return Response.json({
      projects: [{ key: "local-project", name: "Local project", series: [] }],
    });
  });
  renderBoard();
  expect(await screen.findByRole("region", { name: "Overview" })).toBeVisible();
  fireEvent.click(screen.getByRole("radio", { name: "Timeline" }));
  expect(await screen.findByRole("option", { name: "Local project" })).toBeVisible();
  const timeline = screen.getByRole("region", { name: "Timeline · All projects" });
  expect(timeline.querySelector(".tb-tl")).toBeVisible();
  expect(mocks.tasks).toHaveBeenCalledWith(
    expect.stringMatching(/^\/v1\/me\/tasks\/overview\?since=/),
  );
  expect(mocks.tasks).toHaveBeenCalledWith("/v1/me/tasks/tree");
});

it("shares one query cache entry for the Tasks tree and Timeline selector", async () => {
  enableBoard("routes");
  const payload = emptyOverviewPayload();
  mocks.tasks.mockImplementation(async (path: string) =>
    Response.json(path.startsWith("/v1/me/tasks/overview") ? payload : { projects: [] }),
  );
  renderBoard();
  await waitFor(() => expect(mocks.tasks).toHaveBeenCalledWith("/v1/me/tasks/tree"));
  fireEvent.click(screen.getByRole("radio", { name: "Timeline" }));
  expect(await screen.findByRole("region", { name: "Timeline · All projects" })).toBeVisible();
  expect(clients[0].getQueryCache().findAll({ queryKey: ["taskBoard", "tree"] })).toHaveLength(1);
});

it.each(["server", "viewer"] as const)(
  "clears the previous Timeline selector data when the %s changes",
  async (dimension) => {
    enableBoard("timeline");
    const payload = emptyOverviewPayload();
    const changeIdentity = (viewer: string | null) =>
      act(() => {
        mocks.viewer = viewer;
        for (const listener of mocks.identityListeners) listener();
      });
    mocks.tasks.mockImplementation(async (path: string) => {
      const query = new URL(path, "https://example.test");
      const oldIdentity = mocks.server === "server-a" && mocks.viewer === "viewer-a";
      if (query.pathname.endsWith("/overview")) {
        const project = query.searchParams.get("project");
        return Response.json({
          ...payload,
          project,
          timeline: {
            ...payload.timeline,
            closedScopes:
              oldIdentity && !project
                ? [{ projectKey: "shared", groupId: "old-series", name: "Previous viewer series" }]
                : [],
          },
          projects:
            oldIdentity && !project
              ? [
                  { key: "previous", name: "Previous viewer project" },
                  { key: "shared", name: "Shared" },
                ]
              : [{ key: "shared", name: "Shared" }],
        });
      }
      return Response.json({
        projects: [
          {
            key: "shared",
            name: "Shared",
            series: oldIdentity ? [{ id: "old-open", name: "Previous viewer open series" }] : [],
          },
        ],
      });
    });
    renderBoard();
    expect(await screen.findByRole("option", { name: "Previous viewer project" })).toBeVisible();
    fireEvent.change(screen.getByRole("combobox", { name: "Timeline project" }), {
      target: { value: "shared" },
    });
    expect(await screen.findByRole("option", { name: "Previous viewer series" })).toBeVisible();
    expect(
      await screen.findByRole("option", { name: "Previous viewer open series" }),
    ).toBeVisible();
    changeIdentity(null);
    expect(screen.queryByRole("option", { name: "Previous viewer project" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Previous viewer series" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Previous viewer open series" })).toBeNull();
    mocks.tasks.mockClear();
    if (dimension === "server") mocks.server = "server-b";
    changeIdentity(dimension === "server" ? "viewer-a" : "viewer-b");
    await waitFor(() =>
      expect(mocks.tasks).toHaveBeenCalledWith("/v1/me/tasks/overview?project=shared"),
    );
    expect(screen.queryByRole("option", { name: "Previous viewer project" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Previous viewer series" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Previous viewer open series" })).toBeNull();
  },
);

it("keeps Timeline navigation available on direct-link failure and avoids infinite detail spinner", async () => {
  localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: true }));
  mocks.tasks.mockImplementation((path: string) => {
    if (path.startsWith("/v1/me/tasks/overview")) return Promise.reject(new Error("boom"));
    if (path.startsWith("/v1/me/tasks/item")) return Promise.reject(new Error("missing"));
    return Promise.resolve({ entries: [], updated: "2026-12-09T12:00:00Z" });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/task-board?detail=%5B%22src%22%2C%22t1%22%5D#tab=tl"]}>
        <TaskBoardRoute />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const panel = await screen.findByRole("complementary", { name: "Selected item details" });
  expect(await within(panel).findByRole("alert")).toBeVisible();
  fireEvent.click(within(panel).getByRole("button", { name: "Close details panel" }));
  const tlPage = await screen.findByRole("region", { name: "Timeline · All projects" });
  expect(within(tlPage).getByRole("combobox", { name: "Timeline project" })).toBeVisible();
  expect(screen.getByRole("radio", { name: "Overview" })).toBeVisible();
});

it("merges watched session WS frames in place without re-listing all sessions and fetches active delta on discovery", async () => {
  enableBoard("sessions");
  const baseTs = Math.floor(Date.now() / 1000) - 120;
  const first: BoardSession = { id: "first", title: "First", status: "idle", updated_at: baseTs };
  const second: BoardSession = {
    id: "second",
    title: "Second",
    status: "idle",
    updated_at: baseTs,
  };
  mocks.sessions = [first, second];
  renderBoard();
  // Idle sessions sit under the Online scope of the sessions page.
  fireEvent.click(await screen.findByRole("button", { name: /^Online/ }));
  await screen.findByRole("button", { name: "Session details: First" });
  await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
  await waitFor(() =>
    expect(clients[0].isFetching({ queryKey: ["taskBoard", "sessions"] })).toBe(0),
  );
  // Wait for initial per-session details to settle before measuring WS traffic.
  await waitFor(() =>
    expect(clients[0].isFetching({ queryKey: ["taskBoard", "session"] })).toBe(0),
  );

  const listCalls = () =>
    mocks.fetch.mock.calls.filter(([path]) => String(path).startsWith("/v1/sessions?"));
  const detailCallsFor = (id: string) =>
    mocks.fetch.mock.calls.filter(([path]) =>
      String(path).startsWith(`/v1/sessions/${id}?include_preview=true`),
    );

  const listsBefore = listCalls().length;
  const firstDetailsBefore = detailCallsFor("first").length;
  const secondDetailsBefore = detailCallsFor("second").length;

  // Server-shaped unchanged snapshot (includes runner_online/host_online omitted by HTTP)
  // triggers zero HTTP re-lists and zero detail refetches.
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({
        type: "snapshot",
        items: [
          { ...first, runner_online: true, host_online: true },
          { ...second, runner_online: true, host_online: true },
        ],
      }),
    }),
  );
  await waitFor(() =>
    expect(clients[0].isFetching({ queryKey: ["taskBoard", "sessions"] })).toBe(0),
  );
  expect(listCalls()).toHaveLength(listsBefore);
  expect(detailCallsFor("first")).toHaveLength(firstDetailsBefore);
  expect(detailCallsFor("second")).toHaveLength(secondDetailsBefore);

  // Watched session change patches in place: zero /v1/sessions list calls, detail only for changed id.
  const updatedFirst: BoardSession = {
    ...first,
    status: "running",
    updated_at: baseTs + 30,
  };
  mocks.sessions = [updatedFirst, second];
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "changed", items: [updatedFirst] }),
    }),
  );
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Session details: First" })).toHaveClass(
      "state-running",
    ),
  );
  expect(listCalls()).toHaveLength(listsBefore);
  await waitFor(() => expect(detailCallsFor("first").length).toBe(firstDetailsBefore + 1));
  expect(detailCallsFor("second")).toHaveLength(secondDetailsBefore);

  // Unlisted session discovery fetches one active-only delta (updated_after), no archived_only re-list.
  const third: BoardSession = {
    id: "third",
    title: "Third discovered",
    status: "running",
    updated_at: baseTs + 60,
  };
  mocks.sessions = [updatedFirst, second, third];
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "changed", items: [third] }),
    }),
  );
  expect(
    await screen.findByRole("button", { name: "Session details: Third discovered" }),
  ).toBeTruthy();
  const deltaCalls = listCalls().slice(listsBefore);
  expect(deltaCalls).toHaveLength(1);
  const deltaUrl = new URL(String(deltaCalls[0][0]), "https://example.test");
  expect(deltaUrl.searchParams.has("updated_after")).toBe(true);
  expect(deltaUrl.searchParams.has("archived_only")).toBe(false);
});

it("memoizes boardAttention across unrelated UI state changes and recomputes once per input change", async () => {
  enableBoard("sessions");
  mocks.sessions = [
    { id: "first", title: "First", status: "running", updated_at: Math.floor(Date.now() / 1000) },
  ];
  const spy = vi.spyOn(boardAttentionData, "boardAttention");
  renderBoard();
  await screen.findByRole("button", { name: "Session details: First" });
  await waitFor(() => expect(clients[0].isFetching()).toBe(0));

  const callsAfterSettled = spy.mock.calls.length;
  // Opening/closing panels and switching session scopes must not recompute boardAttention;
  // the Tasks view feeds its own scope's tasks, so a view switch is an input change.
  fireEvent.click(screen.getByRole("button", { name: "0 Waiting on me" }));
  fireEvent.click(screen.getByRole("button", { name: "0 Waiting on me" }));
  fireEvent.click(screen.getByRole("button", { name: /^Online/ }));
  fireEvent.click(screen.getByRole("button", { name: /^Running/ }));
  expect(spy.mock.calls.length).toBe(callsAfterSettled);

  // Changing an input recomputes boardAttention once.
  act(() => {
    localStorage.setItem(BOARD_PREFERENCES_KEY, JSON.stringify({ replyTier: true }));
    window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
  });
  expect(spy.mock.calls.length).toBe(callsAfterSettled + 1);
});

it("preserves same-second WS row patches across an in-flight HTTP list refresh", async () => {
  enableBoard("sessions");
  const baseTs = Math.floor(Date.now() / 1000) - 60;
  const staleFirst: BoardSession = {
    id: "first",
    title: "First",
    status: "idle",
    updated_at: baseTs,
    pending_approval_ids: [],
    pending_elicitation_key: undefined,
  };
  mocks.sessions = [staleFirst];
  let holdRefresh: ReturnType<typeof holdListResponse> | null = null;
  const defaultFetch = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.com");
    if (url.pathname === "/v1/sessions" && !url.searchParams.has("archived_only") && holdRefresh) {
      const gate = holdRefresh;
      holdRefresh = null;
      return gate.promise;
    }
    return defaultFetch(path);
  });

  renderBoard();
  // Idle sessions sit under the Online scope of the sessions page.
  fireEvent.click(await screen.findByRole("button", { name: /^Online/ }));
  await screen.findByRole("button", { name: "Session details: First" });
  await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
  await waitFor(() =>
    expect(clients[0].isFetching({ queryKey: ["taskBoard", "sessions"] })).toBe(0),
  );

  // Start a full refresh that returns the older same-second row, then deliver a newer WS frame
  // with the same updated_at carrying pending_approval_ids and pending_elicitation_key.
  const gate = holdListResponse();
  holdRefresh = gate;
  const refreshPromise = clients[0].refetchQueries({ queryKey: ["taskBoard", "sessions"] });
  await waitFor(() => expect(holdRefresh).toBeNull());

  const wsUpdated: BoardSession = {
    ...staleFirst,
    status: "waiting",
    pending_approval_ids: ["req-1"],
    pending_elicitation_key: "elicit-1",
  };
  mocks.sessions = [wsUpdated];
  mocks.prompts.first = [{ id: "req-1", message: "Approve run?" }];
  mocks.promptRevisions.first = "elicit-1";
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "changed", items: [wsUpdated] }),
    }),
  );

  // Let the older HTTP refresh resolve with staleFirst (same updated_at, no pending prompt).
  await act(async () => {
    gate.resolve(Response.json({ data: [staleFirst], has_more: false, last_id: null }));
    await refreshPromise;
  });

  const cached = clients[0].getQueryData<{ rows: BoardSession[] }>(["taskBoard", "sessions"]);
  const row = cached?.rows.find((session) => session.id === "first");
  expect(row?.status).toBe("waiting");
  expect(row?.pending_approval_ids).toEqual(["req-1"]);
  expect(row?.pending_elicitation_key).toBe("elicit-1");
});

it("keeps a WS removed session pruned when an older in-flight delta resolves after removal", async () => {
  enableBoard("sessions");
  const baseTs = Math.floor(Date.now() / 1000) - 60;
  const first: BoardSession = { id: "first", title: "First", status: "idle", updated_at: baseTs };
  const second: BoardSession = {
    id: "second",
    title: "Second",
    status: "idle",
    updated_at: baseTs,
  };
  const third: BoardSession = {
    id: "third",
    title: "Third",
    status: "running",
    updated_at: baseTs + 10,
  };
  mocks.sessions = [first, second];
  let heldDelta: ReturnType<typeof holdListResponse> | null = null;
  let holdNextDelta = false;
  const defaultFetch = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.com");
    if (url.pathname === "/v1/sessions" && url.searchParams.has("updated_after") && holdNextDelta) {
      holdNextDelta = false;
      heldDelta = holdListResponse();
      return heldDelta.promise;
    }
    return defaultFetch(path);
  });

  renderBoard();
  // Idle sessions sit under the Online scope of the sessions page.
  fireEvent.click(await screen.findByRole("button", { name: /^Online/ }));
  await screen.findByRole("button", { name: "Session details: First" });
  await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
  await waitFor(() =>
    expect(clients[0].isFetching({ queryKey: ["taskBoard", "sessions"] })).toBe(0),
  );

  // Trigger a discovery delta for third and hold its HTTP response.
  holdNextDelta = true;
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "changed", items: [third] }),
    }),
  );
  await waitFor(() => expect(heldDelta).not.toBeNull());

  // While the delta is in flight, remove first on the server and deliver the WS removed frame.
  mocks.sessions = [second, third];
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "removed", ids: ["first"] }),
    }),
  );

  // Resolve the older in-flight delta with stale data still containing first.
  act(() =>
    heldDelta!.resolve(
      Response.json({ data: [first, second, third], has_more: false, last_id: null }),
    ),
  );

  // Follow-up delta must run and prune first while keeping third.
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Session details: First" })).toBeNull(),
  );
  expect(screen.getByRole("button", { name: "Session details: Third" })).toBeTruthy();
});

it("discovers an older newly shared session via a bounded updated_after/updated_before window", async () => {
  enableBoard("sessions");
  const nowSec = Math.floor(Date.now() / 1000);
  const current: BoardSession = {
    id: "current",
    title: "Current",
    status: "idle",
    updated_at: nowSec - 10,
  };
  const sharedOlder: BoardSession = {
    id: "shared-older",
    title: "Shared older",
    status: "idle",
    updated_at: nowSec - 5 * 3600,
  };
  mocks.sessions = [current];
  const defaultFetch = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.com");
    if (url.pathname === "/v1/sessions" && !url.searchParams.has("archived_only")) {
      const after = url.searchParams.get("updated_after");
      const before = url.searchParams.get("updated_before");
      const rows = mocks.sessions.filter((session) => {
        if (session.archived) return false;
        const ts = session.updated_at ?? 0;
        if (after != null && ts < Number(after)) return false;
        if (before != null && ts >= Number(before)) return false;
        return true;
      });
      return Response.json({ data: rows, has_more: false, last_id: null });
    }
    return defaultFetch(path);
  });

  renderBoard();
  // Idle sessions sit under the Online scope of the sessions page.
  fireEvent.click(await screen.findByRole("button", { name: /^Online/ }));
  await screen.findByRole("button", { name: "Session details: Current" });
  await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
  await waitFor(() =>
    expect(clients[0].isFetching({ queryKey: ["taskBoard", "sessions"] })).toBe(0),
  );
  const callsBefore = mocks.fetch.mock.calls.length;

  mocks.sessions = [current, sharedOlder];
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "changed", items: [sharedOlder] }),
    }),
  );

  expect(await screen.findByRole("button", { name: "Session details: Shared older" })).toBeTruthy();
  const deltaCalls = mocks.fetch.mock.calls
    .slice(callsBefore)
    .map(([path]) => new URL(String(path), "https://example.test"))
    .filter((url) => url.pathname === "/v1/sessions");
  expect(deltaCalls).toHaveLength(1);
  expect(Number(deltaCalls[0].searchParams.get("updated_after"))).toBe(sharedOlder.updated_at! - 1);
  expect(Number(deltaCalls[0].searchParams.get("updated_before"))).toBe(
    sharedOlder.updated_at! + 2,
  );
});

it("retries incomplete prompt details on subsequent WS items frames with refresh disabled", async () => {
  localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: true }));
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", refresh: 0 }),
  );
  const baseTs = Math.floor(Date.now() / 1000) - 30;
  const awaiting: BoardSession = {
    id: "awaiting",
    title: "Awaiting prompt",
    status: "waiting",
    updated_at: baseTs,
    pending_approval_ids: ["req-1"],
    pending_elicitation_key: "rev-1",
  };
  mocks.sessions = [awaiting];
  // Initial detail fetch returns no pending_elicitations yet (incomplete prompt snapshot).
  mocks.prompts.awaiting = [];
  mocks.promptRevisions.awaiting = "rev-1";

  renderBoard();
  await screen.findByRole("button", { name: "Session details: Awaiting prompt" });
  await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
  await waitFor(() => expect(clients[0].isFetching()).toBe(0));
  const promptCallsBefore = mocks.fetch.mock.calls.filter(([path]) =>
    String(path).startsWith("/v1/sessions/awaiting"),
  ).length;

  // Prompt becomes available; a subsequent real WS items frame retries incomplete prompts.
  mocks.prompts.awaiting = [{ id: "req-1", message: "Approve release?" }];
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({
        type: "changed",
        items: [{ ...awaiting, runner_online: true, host_online: true }],
      }),
    }),
  );
  await waitFor(() => {
    const promptCallsNow = mocks.fetch.mock.calls.filter(([path]) =>
      String(path).startsWith("/v1/sessions/awaiting"),
    ).length;
    expect(promptCallsNow).toBeGreaterThan(promptCallsBefore);
  });
});

it("recomputes memoized boardAttention when a snooze deadline expires", async () => {
  vi.useFakeTimers();
  try {
    const baseMs = Date.UTC(2026, 11, 8, 12, 0, 0);
    vi.setSystemTime(baseMs);
    mocks.info = { task_board_enabled: true, task_board_native_attention_enabled: true };
    localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: true }));
    localStorage.setItem(
      BOARD_PREFERENCES_KEY,
      JSON.stringify({ defaultView: "sessions", refresh: 0 }),
    );
    const baseSec = Math.floor(baseMs / 1000);
    const task: BoardTask = {
      uid: "snoozed-1",
      title: "Snoozed watched task",
      progress: "in-process",
      "omnigent.ai:source": "native",
    };
    mocks.tasks.mockImplementation(async (path: string) => {
      const url = new URL(path, "https://example.test");
      if (url.pathname.endsWith("/sources"))
        return Response.json({
          sources: [{ id: "native", name: "Omnigent", source: null }],
        });
      if (url.pathname.endsWith("/attention"))
        return Response.json({
          items: [
            {
              ref: "native/snoozed-1",
              star: 1,
              watch: true,
              expected_by: baseSec - 3600,
              effective_expected_by: baseSec - 3600,
              snooze_until: baseSec + 5,
              snooze_on_activity: false,
              updated_at: baseSec - 60,
              gone: false,
              starred: true,
              watched: true,
              overdue: true,
              waiting_on_me: false,
              stalled: false,
              stuck: false,
              closed_unticked: false,
              item: task,
              session: null,
            },
          ],
        });
      return Response.json({
        entries: url.searchParams.get("state") === "closed" ? [] : [task],
        updated: new Date(baseMs).toISOString(),
      });
    });

    const spy = vi.spyOn(boardAttentionData, "boardAttention");
    renderBoard();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(screen.getByRole("button", { name: "0 Waiting on me" })).toBeTruthy();
    const callsBefore = spy.mock.calls.length;

    // Advancing past the 5-second snooze deadline recomputes boardAttention and surfaces the item.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(spy.mock.calls.length).toBeGreaterThan(callsBefore);
    expect(screen.getByRole("button", { name: "1 Waiting on me" })).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

it("does not overwrite a same-second WS patch or restore a removed session when an older full refresh finishes after a newer delta", async () => {
  enableBoard("sessions");
  const baseTs = Math.floor(Date.now() / 1000) - 60;
  const first: BoardSession = {
    id: "first",
    title: "First",
    status: "idle",
    updated_at: baseTs,
    pending_approval_ids: [],
    pending_elicitation_key: undefined,
  };
  const doomed: BoardSession = {
    id: "doomed",
    title: "Doomed",
    status: "idle",
    updated_at: baseTs,
  };
  mocks.sessions = [first, doomed];
  let holdFullRefresh: ReturnType<typeof holdListResponse> | null = null;
  const defaultFetch = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.com");
    if (
      url.pathname === "/v1/sessions" &&
      !url.searchParams.has("archived_only") &&
      !url.searchParams.has("updated_after") &&
      holdFullRefresh
    ) {
      const gate = holdFullRefresh;
      holdFullRefresh = null;
      return gate.promise;
    }
    return defaultFetch(path);
  });

  renderBoard();
  // Idle sessions sit under the Online scope of the sessions page.
  fireEvent.click(await screen.findByRole("button", { name: /^Online/ }));
  await screen.findByRole("button", { name: "Session details: First" });
  await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
  await waitFor(() =>
    expect(clients[0].isFetching({ queryKey: ["taskBoard", "sessions"] })).toBe(0),
  );

  // Start an older full refresh and hold it.
  const fullGate = holdListResponse();
  holdFullRefresh = fullGate;
  const refreshPromise = clients[0].refetchQueries({ queryKey: ["taskBoard", "sessions"] });
  await waitFor(() => expect(holdFullRefresh).toBeNull());

  // While the full refresh is in flight:
  // 1) WS patches `first` with same-second approval fields.
  // 2) WS removes `doomed`, triggering a newer delta that returns the fresh `first` and omits `doomed`.
  const freshFirst: BoardSession = {
    ...first,
    status: "waiting",
    updated_at: baseTs,
    pending_approval_ids: ["req-9"],
    pending_elicitation_key: "elicit-9",
  };
  mocks.sessions = [freshFirst];
  act(() => {
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "changed", items: [freshFirst] }),
    });
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "removed", ids: ["doomed"] }),
    });
  });

  // Wait for the newer delta to prune `doomed`.
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Session details: Doomed" })).toBeNull(),
  );

  // Now the older full refresh resolves with stale [first, doomed].
  await act(async () => {
    fullGate.resolve(Response.json({ data: [first, doomed], has_more: false, last_id: null }));
    await refreshPromise;
  });

  const cached = clients[0].getQueryData<{ rows: BoardSession[] }>(["taskBoard", "sessions"]);
  expect(cached?.rows.some((session) => session.id === "doomed")).toBe(false);
  const row = cached?.rows.find((session) => session.id === "first");
  expect(row?.status).toBe("waiting");
  expect(row?.pending_approval_ids).toEqual(["req-9"]);
  expect(row?.pending_elicitation_key).toBe("elicit-9");
});

it("retains in-flight active discovery across a watch-set restart and leaves archive discovery to its scope", async () => {
  localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: true }));
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "sessions", refresh: 0 }),
  );
  const nowSec = Math.floor(Date.now() / 1000);
  const first: BoardSession = {
    id: "first",
    title: "First",
    status: "idle",
    updated_at: nowSec - 60,
  };
  const second: BoardSession = {
    id: "second",
    title: "Second",
    status: "idle",
    updated_at: nowSec - 60,
  };
  const sharedActive: BoardSession = {
    id: "shared-active",
    title: "Shared active",
    status: "running",
    updated_at: nowSec - 10,
  };
  const sharedArchived: BoardSession = {
    id: "shared-archived",
    title: "Shared archived",
    status: "idle",
    archived: true,
    updated_at: nowSec - 300,
  };
  mocks.sessions = [first, second];
  let heldDiscovery: ReturnType<typeof holdListResponse> | null = null;
  let holdFirstDelta = false;
  const defaultFetch = mocks.fetch.getMockImplementation()!;
  mocks.fetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.com");
    if (
      url.pathname === "/v1/sessions" &&
      url.searchParams.has("updated_after") &&
      holdFirstDelta
    ) {
      holdFirstDelta = false;
      heldDiscovery = holdListResponse();
      return heldDiscovery.promise;
    }
    return defaultFetch(path);
  });

  renderBoard();
  // Idle sessions sit under the Online scope of the sessions page.
  fireEvent.click(await screen.findByRole("button", { name: /^Online/ }));
  await screen.findByRole("button", { name: "Session details: First" });
  await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
  await waitFor(() =>
    expect(clients[0].isFetching({ queryKey: ["taskBoard", "sessions"] })).toBe(0),
  );

  // Trigger discovery for sharedActive and hold its HTTP delta.
  holdFirstDelta = true;
  mocks.sessions = [first, sharedActive];
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "changed", items: [sharedActive] }),
    }),
  );
  await waitFor(() => expect(heldDiscovery).not.toBeNull());

  // Force a watch-set restart (`ids` change) while the discovery delta is still in flight.
  act(() => {
    clients[0].setQueryData<{ rows: BoardSession[]; startedAt: number }>(
      ["taskBoard", "sessions"],
      (prev) => (prev ? { ...prev, rows: [first] } : prev),
    );
  });

  // Resolve the superseded HTTP response; the new effect must re-fetch and surface sharedActive.
  act(() =>
    heldDiscovery!.resolve(
      Response.json({ data: [first, sharedActive], has_more: false, last_id: null }),
    ),
  );
  expect(
    await screen.findByRole("button", { name: "Session details: Shared active" }),
  ).toBeTruthy();

  // Archive discovery must not start an archive list read on an active scope.
  mocks.sessions = [first, sharedActive, sharedArchived];
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({ type: "changed", items: [sharedArchived] }),
    }),
  );
  await waitFor(() => {
    const cached = clients[0].getQueryData<{ rows: BoardSession[] }>(["taskBoard", "sessions"]);
    expect(cached?.rows.some((session) => session.id === "shared-archived")).toBe(false);
    expect(mocks.fetch.mock.calls.some(([path]) => String(path).includes("archived_only"))).toBe(
      false,
    );
  });
});

it("does not invalidate session details when WS snapshot has nested nulls or reordered labels", async () => {
  enableBoard("sessions");
  const baseTs = Math.floor(Date.now() / 1000) - 60;
  const httpRow = {
    id: "first",
    title: "First",
    status: "idle" as const,
    updated_at: baseTs,
    labels: { a: "1", b: "2" },
    family: { root_id: "first" },
  } as unknown as BoardSession;
  mocks.sessions = [httpRow];

  renderBoard();
  // Idle sessions sit under the Online scope of the sessions page.
  fireEvent.click(await screen.findByRole("button", { name: /^Online/ }));
  await screen.findByRole("button", { name: "Session details: First" });
  await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
  await waitFor(() => expect(clients[0].isFetching()).toBe(0));

  const detailCalls = () =>
    mocks.fetch.mock.calls.filter(([path]) =>
      String(path).startsWith("/v1/sessions/first?include_preview=true"),
    ).length;
  const before = detailCalls();

  // Server WS snapshot includes nested null keys omitted by HTTP and reordered labels keys.
  act(() =>
    sockets.at(-1)?.onmessage?.({
      data: JSON.stringify({
        type: "snapshot",
        items: [
          {
            id: "first",
            title: "First",
            status: "idle",
            updated_at: baseTs,
            runner_online: true,
            host_online: true,
            labels: { b: "2", a: "1" },
            family: { root_id: "first", pinned_at: null },
          },
        ],
      }),
    }),
  );
  await waitFor(() => expect(clients[0].isFetching()).toBe(0));
  expect(detailCalls()).toBe(before);
});

it("wakes attention deadlines past inclusive 24h cutoffs and at 20m silent-session onset", async () => {
  vi.useFakeTimers();
  try {
    const baseMs = Date.UTC(2026, 11, 8, 12, 0, 0);
    vi.setSystemTime(baseMs);
    localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: true }));
    localStorage.setItem(
      BOARD_PREFERENCES_KEY,
      JSON.stringify({ defaultView: "sessions", refresh: 0 }),
    );
    const baseSec = Math.floor(baseMs / 1000);
    // Running session that is 19m55s idle (5 seconds before the 20-minute silent onset)
    // plus a failed session whose 24h exception window expires in 2 seconds.
    mocks.sessions = [
      {
        id: "almost-silent",
        title: "Almost silent",
        status: "running",
        updated_at: baseSec - 1195,
      },
      {
        id: "expiring-fail",
        title: "Expiring failure",
        status: "failed",
        updated_at: baseSec - 86_398,
        ended_at: baseSec - 86_398,
      },
    ];

    renderBoard();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(screen.getByRole("button", { name: "1 Exceptions" })).toBeTruthy();

    // Advancing 2s crosses the inclusive 24h cutoff -> expiring-fail drops from Exceptions.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_100);
    });
    // The exceptions chip hides at zero.
    expect(screen.queryByRole("button", { name: /Exceptions/ })).toBeNull();

    // Advancing 4s more crosses the 20-minute silent onset -> useBoardSilentSessions probes
    // /items and marks almost-silent as a silent-session exception.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(
      mocks.fetch.mock.calls.some(([path]) =>
        String(path).includes("/v1/sessions/almost-silent/items"),
      ),
    ).toBe(true);
    expect(screen.getByRole("button", { name: "1 Exceptions" })).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});
