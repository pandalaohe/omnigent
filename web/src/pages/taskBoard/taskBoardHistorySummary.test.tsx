import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { installResizableWidth } from "@/test/resizableWidth";
import { TaskBoardHistory } from "./TaskBoardHistory";
import { DAY_MS, localDayKey, localDayStart } from "./taskBoardHistoryQuery";

const mocks = vi.hoisted(() => ({ fetch: vi.fn(), counts: [] as URL[] }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (...args: unknown[]) => mocks.fetch(...args),
}));

const NOW = new Date("2026-12-11T12:00:00").getTime();
const TRACKER = "src:tracker";
const QUIET = "src:quiet";

function countsPayload(to: number) {
  const day = localDayKey(localDayStart(to - 1));
  return {
    closed: 6,
    opened: 0,
    done: 4,
    failed: 1,
    cancelled: 1,
    groups: 2,
    projects: [
      { project: TRACKER, closed: 5, opened: 0, done: 3, failed: 1, cancelled: 1, groups: 1 },
      { project: QUIET, closed: 1, opened: 0, done: 1, failed: 0, cancelled: 0, groups: 1 },
    ],
    days: [
      { day, project: TRACKER, closed: 5, opened: 0, done: 3, failed: 1, cancelled: 1 },
      { day, project: QUIET, closed: 1, opened: 0, done: 1, failed: 0, cancelled: 0 },
    ],
  };
}

function mockServer() {
  mocks.fetch.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://example.test");
    if (url.pathname === "/v1/sessions/projects") return Response.json([]);
    if (url.pathname === "/v1/me/tasks/counts") {
      mocks.counts.push(url);
      const to = Date.parse(url.searchParams.get("to") ?? "");
      return Response.json(countsPayload(to));
    }
    if (url.pathname === "/v1/me/tasks/summary")
      return Response.json({
        projects: [
          {
            project: TRACKER,
            open: 1,
            done: 4,
            cancelled: 1,
            firstAt: new Date(NOW - 10 * DAY_MS).toISOString(),
            lastDoneAt: new Date(NOW - 2 * DAY_MS).toISOString(),
          },
          {
            project: QUIET,
            open: 1,
            done: 1,
            cancelled: 0,
            firstAt: null,
            lastDoneAt: null,
          },
        ],
      });
    if (url.pathname === "/v1/me/tasks/project-usage")
      return Response.json({
        projects: [
          {
            project_id: TRACKER,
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
          {
            project_id: QUIET,
            cost_usd: 30.5,
            input_tokens: 1,
            cached_tokens: 0,
            cache_write_tokens: 0,
            output_tokens: 1,
            total_tokens: 2,
            active_seconds: 600,
            active_since: "2026-12-10",
            first_day: "2026-12-10",
            last_day: "2026-12-10",
            models: {},
          },
        ],
        truncated: false,
      });
    if (url.pathname === "/v1/me/tasks/account-spend")
      return Response.json({ cost_usd: 20.5, priced_days: 3 });
    if (url.pathname === "/v1/me/tasks/search/options")
      return Response.json({ hosts: ["alpha"], agents: ["claude", "codex"], series: [] });
    if (url.pathname === "/v1/me/tasks/summary/groups")
      return Response.json({
        project: url.searchParams.get("project"),
        groups: [
          {
            group: "g1",
            label: "Series One",
            closed: 5,
            done: 3,
            failed: 1,
            cancelled: 1,
            latest: new Date(NOW - 2 * DAY_MS).toISOString(),
            days: [],
          },
        ],
      });
    if (url.pathname === "/v1/me/tasks/item/sessions")
      return Response.json({
        source: url.searchParams.get("source"),
        uid: url.searchParams.get("uid"),
        sessions: [
          {
            session: "0123456789abcdef0123456789abcdef",
            firstAt: new Date(NOW - 3 * DAY_MS).toISOString(),
            lastAt: new Date(NOW - 3 * DAY_MS + 3600_000).toISOString(),
          },
        ],
        truncated: false,
      });
    if (url.pathname === "/v1/me/tasks")
      return Response.json({
        entries: [
          {
            "@type": "Task",
            uid: "task-1",
            updated: new Date(NOW - 2 * DAY_MS).toISOString(),
            title: "Ship the summary",
            progress: "completed",
            progressUpdated: new Date(NOW - 2 * DAY_MS).toISOString(),
            "omnigent.ai:source": "tracker",
            "omnigent.ai:key": "TRK-7",
            "omnigent.ai:workedBy": [
              {
                session: "0123456789abcdef0123456789abcdef",
                from: new Date(NOW - 3 * DAY_MS).toISOString(),
                to: new Date(NOW - 3 * DAY_MS + 3600_000).toISOString(),
                agent: "claude",
              },
            ],
          },
        ],
      });
    return Response.json({});
  });
}

function renderHistory() {
  installResizableWidth(800);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onSelect = vi.fn();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TaskBoardHistory tasks={[]} now={NOW} onSelect={onSelect} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, onSelect, client };
}

async function openSummary() {
  fireEvent.click(await screen.findByRole("radio", { name: "Summary" }));
  return screen.findByRole("region", { name: "Summary" });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  mocks.fetch.mockReset();
  mocks.counts = [];
});

it("switches the request window with the period control", async () => {
  mockServer();
  renderHistory();
  await openSummary();
  await waitFor(() => expect(mocks.counts.length).toBeGreaterThan(0));
  const periodWindow = (url: URL) =>
    (Date.parse(url.searchParams.get("to") ?? "") -
      Date.parse(url.searchParams.get("from") ?? "")) /
    DAY_MS;
  const current = () =>
    mocks.counts.filter((url) => url.searchParams.get("include_groups") === "1").at(-1)!;
  expect(Math.round(periodWindow(current()))).toBe(84);
  fireEvent.click(screen.getByRole("radio", { name: "1 week" }));
  await waitFor(() => expect(Math.round(periodWindow(current()))).toBe(7));
});

it("orders project rows by the chosen sort and filters by cost", async () => {
  mockServer();
  const view = renderHistory();
  await openSummary();
  await screen.findByText("tracker");
  const order = () =>
    [...view.container.querySelectorAll(".s-project")].map((row) => row.textContent ?? "");
  expect(order()[0]).toContain("tracker");
  fireEvent.click(screen.getByRole("radio", { name: "Costliest" }));
  await waitFor(() => expect(order()[0]).toContain("quiet"));
  fireEvent.click(screen.getByRole("radio", { name: "≥ $10" }));
  await waitFor(() => expect(order()).toHaveLength(2));
});

it("expands a project into series, tasks and sessions", async () => {
  mockServer();
  const view = renderHistory();
  const summary = await openSummary();
  // Counts arrive after the region, so the first project row appears a tick later.
  await waitFor(() => expect(summary.querySelector(".s-project")).toBeTruthy());
  const project = summary.querySelector(".s-project") as HTMLElement;
  fireEvent.click(project.querySelector(".s-row") as HTMLElement);
  const series = await within(project).findByRole("button", { name: /Series One/ });
  fireEvent.click(series);
  expect(await within(project).findByRole("button", { name: /Ship the summary/ })).toBeTruthy();
  // The session row joins the board's authorized session list for host, agent and price.
  view.client.setQueryData(["taskBoard", "sessions"], {
    rows: [
      {
        id: "0123456789abcdef0123456789abcdef",
        status: "idle",
        agent_id: "claude",
        host_id: "host-alpha-1234",
        title: "First session",
        total_cost_usd: 0.5,
      },
    ],
    startedAt: 0,
  });
  fireEvent.click(within(project).getByRole("button", { name: /Ship the summary/ }));
  expect(await screen.findByText("host-alp")).toBeTruthy();
  expect(screen.getByText("$0.50")).toBeTruthy();
  expect(screen.getByRole("link").getAttribute("href")).toBe("/c/0123456789abcdef0123456789abcdef");
  expect(screen.getByRole("button", { name: "Open the task details" })).toBeTruthy();
});

it("opens the query sub-tab with the project filter from a project row", async () => {
  mockServer();
  renderHistory();
  const summary = await openSummary();
  await waitFor(() => expect(summary.querySelector(".s-project")).toBeTruthy());
  const project = summary.querySelector(".s-project") as HTMLElement;
  fireEvent.click(within(project).getByRole("button", { name: "Query this project's tasks" }));
  const mode = await screen.findByRole("radiogroup", { name: "History view" });
  expect(within(mode).getByRole("radio", { name: "Query" }).getAttribute("aria-checked")).toBe(
    "true",
  );
  // The hand-off really searches this project's closed tasks.
  await waitFor(() => {
    const search = mocks.fetch.mock.calls
      .map(([path]) => new URL(String(path), "https://example.test"))
      .filter((url) => url.pathname === "/v1/me/tasks/search")
      .at(-1);
    expect(search?.searchParams.get("project")).toBe(TRACKER);
  });
});

it("filters with a legend chip and adds a custom range chip on drag", async () => {
  mockServer();
  renderHistory();
  const summary = await openSummary();
  const legendOf = () => summary.querySelector(".hc-h") as HTMLElement;
  await waitFor(() => expect(legendOf().querySelectorAll("button").length).toBeGreaterThan(0));
  let settled = legendOf().innerHTML;
  // The chart re-renders as the year read lands, so click once its markup settles.
  await waitFor(() => {
    const markup = legendOf().innerHTML;
    if (markup !== settled) {
      settled = markup;
      throw new Error("legend still rendering");
    }
  });
  fireEvent.click(within(legendOf()).getByRole("button", { name: /tracker/ }));
  // The legend chip is the project filter: only the picked project keeps a row.
  await waitFor(() => expect(summary.querySelectorAll(".s-project")).toHaveLength(1));
  const chart = summary.querySelector(".hc svg") as SVGElement;
  // jsdom reports a zero-size box; give the chart its drawn width so a drag maps days.
  vi.spyOn(chart, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    left: 0,
    top: 0,
    right: 800,
    bottom: 200,
    width: 800,
    height: 200,
    toJSON: () => ({}),
  } as DOMRect);
  fireEvent.pointerDown(chart, { clientX: 100 });
  fireEvent.pointerMove(chart, { clientX: 400 });
  fireEvent.pointerUp(chart, { clientX: 400 });
  expect(await screen.findByText(/Custom range/)).toBeTruthy();
});
