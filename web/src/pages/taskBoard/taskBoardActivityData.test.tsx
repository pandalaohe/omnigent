import { boardDefaults } from "./taskBoardPreferences";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { taskBoardFixture, dailyRepositoryFixture } from "./taskBoardFixtures";
import { TaskBoardActivity } from "./TaskBoardActivity";
import { TaskBoardSources } from "./TaskBoardSources";
import { TaskSourceDetails } from "./TaskSourceDetails";
import type { BoardTask } from "./taskBoardData";
import { TaskBoardToday } from "./TaskBoardToday";
import { repositoryCommitTotals } from "./taskBoardActivityData";

const fetcher = vi.hoisted(() => vi.fn());
const serverInfoState = vi.hoisted(() => ({
  usage_board_enabled: false,
  single_user: false,
  accounts_enabled: false,
  login_url: null as string | null,
  push_credentials_required: true,
}));

it("shows Today decisions by source visibility regardless of language or prefix", () => {
  const task: BoardTask = {
    uid: "task",
    title: "Release plan",
    "omnigent.ai:source": "example",
    "omnigent.ai:sourceDisplay": {
      version: 1,
      quotes: [
        {
          id: "shown",
          task: { source: "example", uid: "task" },
          text: "按表格更新这条来自外部来源的决定",
        },
        {
          id: "hidden",
          task: { source: "example", uid: "task" },
          text: "Internal draft wording",
          showInSummary: false,
        },
      ],
    },
  };
  render(<TaskBoardToday tasks={[task]} sessions={[]} caches={{}} now={0} onSelect={vi.fn()} />);
  expect(screen.getByText(/按表格更新/)).toBeTruthy();
  expect(screen.queryByText(/Internal draft wording/)).toBeNull();
});

it("shows the frozen Taipei 225 repository commits beside 172 linked without assigning links to repositories", () => {
  const { cache, now } = dailyRepositoryFixture(Intl.DateTimeFormat().resolvedOptions().timeZone);
  const { container } = render(
    <TaskBoardToday
      tasks={cache.tasks}
      sessions={[]}
      caches={{ example: cache }}
      now={now}
      onSelect={vi.fn()}
    />,
  );
  expect(screen.getByText("225").parentElement?.textContent).toContain("Repository commits");
  expect(screen.getByText("172").parentElement?.textContent).toContain("Task-linked commits");
  expect(
    [...container.querySelectorAll(".td-roots em")]
      .map((node) => Number(node.textContent))
      .reduce((a, b) => a + b, 0),
  ).toBe(225);
  expect(container.querySelectorAll(".td-roots span")).toHaveLength(6);
  expect(screen.queryByText(/Partial/)).toBeNull();
});

it("marks a missing repository/day unavailable and keeps a partial sum, including known zero", () => {
  const { cache, now } = dailyRepositoryFixture(Intl.DateTimeFormat().resolvedOptions().timeZone);
  const days = cache.display.repositoryDailyCommits!;
  days[0].date = "2026-11-02";
  days[1].totalCommits = 0;
  const totals = repositoryCommitTotals({ example: cache }, now);
  expect(totals).toMatchObject({ total: 181, partial: true });
  expect(totals.rows).toContainEqual({ repository: "Repository 1", count: null });
  expect(totals.rows).toContainEqual({ repository: "Repository 2", count: 0 });
  render(
    <TaskBoardToday
      tasks={cache.tasks}
      sessions={[]}
      caches={{ example: cache }}
      now={now}
      onSelect={vi.fn()}
    />,
  );
  expect(screen.getByText("Repository 1").parentElement?.textContent).toContain("Unavailable");
  expect(screen.getByText("181").parentElement?.textContent).toContain("Partial");
  expect(screen.getByText("172")).toBeTruthy();
});

it("deduplicates repeated repositories, withholds conflicting totals and incompatible zones, and retains exact integers", () => {
  const { cache, now } = dailyRepositoryFixture(Intl.DateTimeFormat().resolvedOptions().timeZone);
  expect(repositoryCommitTotals({ first: cache, second: cache }, now).total).toBe(225);
  const other = structuredClone(cache);
  other.display.repositoryDailyCommits![0].totalCommits = 27;
  expect(repositoryCommitTotals({ first: cache, second: other }, now)).toMatchObject({
    total: 199,
    partial: true,
  });
  cache.display.repositoryDailyCommits![0].timeZone = "America/New_York";
  cache.display.repositoryDailyCommits![1].totalCommits = 12345;
  const { container } = render(
    <TaskBoardToday
      tasks={[]}
      sessions={[]}
      caches={{ example: cache }}
      now={now}
      onSelect={vi.fn()}
    />,
  );
  expect(container.querySelector(".td-roots")?.textContent).toContain("12345");
  expect(screen.getByText("Repository 1").parentElement?.textContent).toContain("Unavailable");
  expect(repositoryCommitTotals({}, now)).toMatchObject({ total: null, partial: true });
});
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => serverInfoState,
}));
vi.mock("@/lib/identity", () => ({ authenticatedFetch: fetcher }));
afterEach(() => {
  serverInfoState.single_user = false;
  serverInfoState.accounts_enabled = false;
  serverInfoState.login_url = null;
  serverInfoState.push_credentials_required = true;
  cleanup();
  fetcher.mockReset();
});
it("hides empty source rows and offers the entire long source value on demand", () => {
  const long = "Source text ".repeat(50);
  const { container } = wrap(
    <TaskSourceDetails
      display={{
        version: 1,
        rows: [
          { id: "empty", label: "Empty field", value: "None" },
          { id: "long", label: "Details", value: long },
          { id: "zero", label: "Count", value: "0" },
        ],
      }}
    />,
  );
  expect(screen.queryByText("Empty field")).toBeNull();
  expect(screen.getByText("0")).toBeTruthy();
  expect(container.querySelector(".tb-fold-value.collapsed")?.textContent).toBe(long);
  fireEvent.click(screen.getByRole("button", { name: "Show more" }));
  expect(container.querySelector(".tb-fold-value.collapsed")).toBeNull();
  expect(screen.getByRole("button", { name: "Show less" }).getAttribute("aria-expanded")).toBe(
    "true",
  );
});
function wrap(ui: React.ReactNode) {
  return render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })}
    >
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}
it("translates the Today closed-count tile", async () => {
  fetcher.mockImplementation(async () => Response.json({ entries: [] }));
  const { container } = wrap(
    <TaskBoardActivity view="today" tasks={[]} sessions={[]} onSelect={vi.fn()} />,
  );
  expect(await screen.findByText("Closed today")).toBeTruthy();
  expect(container.textContent).not.toContain("toclosedDay.closed");
});
it("keeps aliases local and requires a named counted confirmation before deletion", async () => {
  const source = { ...taskBoardFixture().sources[0], counts: { open: 2, closed: 3, gone: 1 } };
  const update = vi.fn();
  fetcher.mockResolvedValue(new Response(null, { status: 204 }));
  wrap(
    <TaskBoardSources
      sources={[source]}
      preferences={{
        ...boardDefaults,
        view: "settings",
        mode: "order",
        focus: [],
        aliases: {},
        hiddenSources: [],
        pinnedQuota: [],
      }}
      update={update}
    />,
  );
  fireEvent.change(screen.getByLabelText("Display name for Engineering"), {
    target: { value: "Local name" },
  });
  expect(update).toHaveBeenCalledWith({ aliases: { engineering: "Local name" } });
  expect(fetcher).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Delete source" }));
  expect(screen.getByText(/Engineering and its 6 stored tasks/)).toBeTruthy();
  expect(fetcher).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(fetcher).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Delete source" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete source" }));
  await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Deleted Engineering."));
  expect(fetcher).toHaveBeenCalledWith("/v1/me/tasks/sources/engineering", { method: "DELETE" });
});

it("reports browser storage failures and interpolates issue paths", () => {
  const source = {
    ...taskBoardFixture().sources[0],
    issues: [{ code: "missing_property", path: "entries[0].uid" }],
  };
  wrap(
    <TaskBoardSources
      sources={[source]}
      preferences={{
        ...boardDefaults,
        view: "settings",
        mode: "order",
        focus: [],
        aliases: {},
        hiddenSources: [],
        pinnedQuota: [],
      }}
      update={() => false}
    />,
  );
  expect(screen.getByText("A required property is missing: entries[0].uid")).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Display name for Engineering"), {
    target: { value: "Local" },
  });
  expect(screen.getByRole("status").textContent).toContain("Browser storage could not save it");
});

it("offers an available standards reference before a source is connected", () => {
  wrap(
    <TaskBoardSources
      sources={[]}
      preferences={{
        ...boardDefaults,
        view: "settings",
        mode: "order",
        focus: [],
        aliases: {},
        hiddenSources: [],
        pinnedQuota: [],
      }}
      update={vi.fn()}
    />,
  );
  expect(screen.getByRole("link", { name: "JSCalendar reference" }).getAttribute("href")).toBe(
    "https://www.rfc-editor.org/rfc/rfc8984.html",
  );
});

it("uses the effective credential requirement for task sources on one machine", () => {
  const source = taskBoardFixture().sources[0];
  const prefs = {
    ...boardDefaults,
    view: "settings" as const,
    mode: "order" as const,
    focus: [],
    aliases: {},
    hiddenSources: [],
    pinnedQuota: [],
  };
  serverInfoState.single_user = true;
  serverInfoState.push_credentials_required = false;
  const view = wrap(<TaskBoardSources sources={[source]} preferences={prefs} update={vi.fn()} />);
  expect(view.container.textContent).toMatch(/no api key is needed on this machine/i);
  expect(view.container.textContent).not.toContain("Authorization: Bearer");

  view.unmount();
  serverInfoState.push_credentials_required = true;
  for (const login of ["/login", "/auth/login"]) {
    serverInfoState.login_url = login;
    serverInfoState.accounts_enabled = login === "/login";
    const authenticated = wrap(
      <TaskBoardSources sources={[source]} preferences={prefs} update={vi.fn()} />,
    );
    expect(authenticated.container.textContent).toContain(
      login === "/login"
        ? "Authorization: Bearer <your tasks-scoped key>"
        : "Authorization: Bearer <your access token>",
    );
    authenticated.unmount();
  }
});
