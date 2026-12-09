import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { sessionIdForPanel, TaskBoardSessionDetail, TaskBoardSessions } from "./TaskBoardSessions";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { TaskBoardDetail } from "./TaskBoardDetail";
import { taskIdentity } from "./taskBoardData";
import {
  archivedToday,
  boardSessionRows,
  clipDisplayColumns,
  recentSessionFacts,
  sessionGroups,
  sessionPlanSummary,
  sessionWaitingState,
} from "./taskBoardSessionData";
import type { BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import type { DisplaySession } from "./taskBoardDisplay";
import type { SourceCache } from "./taskBoardSnapshotData";

const now = Date.parse("2026-11-12T04:00:00Z"),
  asOf = new Date(now).toISOString();
const fetcher = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", () => ({ authenticatedFetch: fetcher }));
const clients: QueryClient[] = [];
afterEach(() => {
  cleanup();
  clients.forEach((client) => client.clear());
  clients.length = 0;
  fetcher.mockClear();
  vi.restoreAllMocks();
});

const session = (id: string, change: Partial<DisplaySession> = {}): DisplaySession => ({
  id,
  task: { source: "source", uid: "task" },
  role: "root",
  agentId: "codex",
  label: id,
  title: `Title ${id}`,
  status: "running",
  createdAt: asOf,
  lastActivityAt: asOf,
  idleSeconds: 0,
  ...change,
});

const task = (sessions: DisplaySession[]): BoardTask => ({
  uid: "task",
  title: "Linked task",
  "omnigent.ai:source": "source",
  "omnigent.ai:sourceDisplay": {
    version: 1,
    identity: { key: "ENG-1", label: "Linked task", groupId: "work", groupBadge: "W" },
    sessions,
  },
});

function mount(
  tasks: BoardTask[],
  sessions: BoardSession[] = [],
  options: {
    details?: BoardSession[];
    sourceCaches?: Record<string, SourceCache>;
    projects?: { id: string; name: string }[];
    replyTier?: boolean;
    bySession?: (path: string) => unknown;
  } = {},
) {
  vi.spyOn(Date, "now").mockReturnValue(now);
  fetcher.mockImplementation(async (path: string) => {
    if (path.startsWith("/v1/me/tasks/by-session")) {
      return Response.json(
        options.bySession ? options.bySession(path) : { session: "", entries: [] },
      );
    }
    if (path === "/v1/sessions/projects") return Response.json(options.projects ?? []);
    if (path.includes("/sessions/")) {
      return Response.json(
        (options.details ?? sessions).find((row) => path.includes(`/sessions/${row.id}?`)),
      );
    }
    return Response.json(tasks[0] ?? {});
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  clients.push(client);
  const view = vi.fn();
  function Board({ currentSessions }: { currentSessions: BoardSession[] }) {
    const sidePanel = useBoardSidePanel();
    const sessionId = sessionIdForPanel(sidePanel.item);
    const selectedTask = tasks.find((item) => taskIdentity(item) === sidePanel.item);
    return (
      <div className="tb-page">
        <TaskBoardSessions
          tasks={tasks}
          sessions={currentSessions}
          replyTier={options.replyTier}
          sourceCaches={options.sourceCaches}
          sidePanel={sidePanel}
          onView={view}
        />
        <SidePanel controller={sidePanel} title="Selected item details">
          {sessionId ? (
            <TaskBoardSessionDetail
              sessionId={sessionId}
              sessions={currentSessions}
              tasks={tasks}
              sourceCaches={options.sourceCaches}
              sidePanel={sidePanel}
            />
          ) : selectedTask ? (
            <TaskBoardDetail
              task={selectedTask}
              tasks={tasks}
              sessions={currentSessions}
              inSidePanel
              onClose={sidePanel.close}
              onSelect={(item) => sidePanel.open(taskIdentity(item))}
            />
          ) : null}
        </SidePanel>
      </div>
    );
  }
  const content = (currentSessions: BoardSession[]) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Board currentSessions={currentSessions} />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const rendered = render(content(sessions));
  return {
    ...rendered,
    view,
    client,
    updateSessions: (value: BoardSession[]) => rendered.rerender(content(value)),
  };
}

it("clips keys to 20 display columns accounting for East Asian wide characters", () => {
  expect(clipDisplayColumns("SHORT-1", 20)).toBe("SHORT-1");
  expect(clipDisplayColumns("12345678901234567890", 20)).toBe("12345678901234567890");
  expect(clipDisplayColumns("123456789012345678901", 20)).toBe("1234567890123456789…");
  expect(clipDisplayColumns("十个汉字刚好二十列宽", 20)).toBe("十个汉字刚好二十列宽");
  expect(clipDisplayColumns("十一个汉字超过二十列宽度", 20)).toBe("十一个汉字超过二十…");
});

it("computes D2 plan summaries and distinguishes waiting-on-user from offered-to-parent cards", () => {
  expect(sessionPlanSummary(session("none"))).toBeNull();
  expect(
    sessionPlanSummary(
      session("planned", {
        steps: [
          { id: "1", kind: "plan", label: "A", state: "done" },
          { id: "2", kind: "plan", label: "B", state: "current" },
          { id: "3", kind: "plan", label: "C", state: "future" },
        ],
      }),
    ),
  ).toEqual({ done: 1, total: 3, percent: 33, currentLabel: "B" });

  const offered = boardSessionRows(
    [],
    [
      {
        id: "child",
        status: "running",
        parent_session_id: "parent",
        pending_approval_ids: ["e-1"],
        pending_elicitations: [
          {
            elicitation_id: "e-1",
            params: {
              message: "Child card",
              triage: {
                offer_id: "off-1",
                root_session_id: "parent",
                mode: "answer",
                state: "offered",
              },
            },
          },
        ],
      },
    ],
  )[0];
  expect(sessionWaitingState(offered)).toMatchObject({ needsMe: false, offeredToParent: true });

  const reviewOnly = boardSessionRows(
    [],
    [{ id: "rev", status: "idle", reply_state: "done_for_review" }],
  )[0];
  expect(sessionWaitingState(reviewOnly)).toMatchObject({ needsMe: false, offeredToParent: false });

  const archived = boardSessionRows(
    [],
    [{ id: "old", status: "archived", archived: true, reply_state: "needs_reply" }],
  )[0];
  expect(sessionWaitingState(archived)).toMatchObject({ needsMe: false, offeredToParent: false });
});

it("defaults to running scope, keeps active parents visible, aligns D2 plan column, and distinguishes running vs idle icons", async () => {
  const native: BoardSession[] = [
    {
      id: "parent-idle",
      title: "Coordinator session",
      status: "idle",
      agent_id: "claude",
      host_id: "h-main",
      project_id: "proj-1",
      updated_at: now / 1000 - 120,
      last_message_preview: "Coordinating child tasks",
    },
    {
      id: "child-run",
      title: "Worker session",
      status: "running",
      parent_session_id: "parent-idle",
      agent_id: "codex",
      host_id: "h-main",
      project_id: "proj-1",
      updated_at: now / 1000 - 10,
      last_message_preview: "Running unit tests",
      todos: [
        { content: "Read spec", status: "completed" },
        { content: "Implement", status: "in_progress", activeForm: "Implementing layout" },
        { content: "Verify", status: "pending" },
      ],
    },
    {
      id: "solo-idle",
      title: "Quiet idle session",
      status: "idle",
      agent_id: "pi",
      host_id: "h-win",
      project_id: "proj-2",
      updated_at: now / 1000 - 300,
    },
    {
      id: "wait-reply",
      title: "Needs user reply",
      status: "idle",
      reply_state: "needs_reply",
      agent_id: "claude",
      host_id: "h-main",
      project_id: "proj-1",
      updated_at: now / 1000 - 60,
    },
    {
      id: "child-offered",
      title: "Child card offered to parent",
      status: "running",
      parent_session_id: "parent-idle",
      agent_id: "antigravity",
      host_id: "h-main",
      project_id: "proj-1",
      updated_at: now / 1000 - 20,
      pending_approval_ids: ["e-1"],
      pending_elicitations: [
        {
          elicitation_id: "e-1",
          params: {
            message: "Check parent",
            triage: {
              offer_id: "off-1",
              root_session_id: "parent-idle",
              mode: "answer",
              state: "offered",
            },
          },
        },
      ],
    },
  ];
  const { container } = mount([], native, {
    projects: [
      { id: "proj-1", name: "Core App" },
      { id: "proj-2", name: "Docs" },
    ],
  });
  const region = screen.getByRole("region", { name: "Sessions" });
  const scopeGroup = within(region).getByRole("group", { name: "Session scope" });
  expect(
    within(scopeGroup)
      .getByRole("button", { name: /Running/ })
      .getAttribute("aria-pressed"),
  ).toBe("true");
  expect(
    within(region).getByRole("button", { name: "Session details: Coordinator session" }),
  ).toBeTruthy();
  expect(
    within(region).getByRole("button", { name: "Session details: Worker session" }),
  ).toBeTruthy();
  expect(
    within(region).getByRole("button", { name: "Session details: Needs user reply" }),
  ).toBeTruthy();
  expect(
    within(region).queryByRole("button", { name: "Session details: Quiet idle session" }),
  ).toBeNull();
  const head = container.querySelector(".tb-s2-head");
  expect(head?.textContent).toContain("Plan");
  expect(head?.textContent).toContain("Project");
  expect(head?.textContent).toContain("Activity");
  const childRow = container.querySelector('[data-session-id="child-run"]')!;
  expect(childRow.querySelector(".tb-s2-plan")?.textContent).toContain("1/3");
  const parentRow = container.querySelector('[data-session-id="parent-idle"]')!;
  expect(parentRow.querySelector(".tb-s2-plan")?.textContent?.trim()).toBe("—");
  expect(childRow.querySelector('.tb-s2-icon[data-state="running"]')).toBeTruthy();
  expect(parentRow.querySelector('.tb-s2-icon[data-state="idle"]')).toBeTruthy();
  expect(
    container.querySelector('[data-session-id="wait-reply"] .tb-s2-icon[data-state="waiting"]'),
  ).toBeTruthy();
  const offeredRow = container.querySelector('[data-session-id="child-offered"]')!;
  expect(offeredRow.querySelector('.tb-s2-icon[data-state="waiting"]')).toBeNull();
  expect(offeredRow.textContent).toContain("Parent");
  fireEvent.click(within(scopeGroup).getByRole("button", { name: /Online/ }));
  expect(
    within(region).getByRole("button", { name: "Session details: Quiet idle session" }),
  ).toBeTruthy();
  // Filter by host and search
  fireEvent.change(within(region).getByRole("combobox", { name: "Filter by host" }), {
    target: { value: "h-win" },
  });
  expect(
    within(region).getByRole("button", { name: "Session details: Quiet idle session" }),
  ).toBeTruthy();
  expect(
    within(region).queryByRole("button", { name: "Session details: Needs user reply" }),
  ).toBeNull();
  fireEvent.click(within(region).getByRole("button", { name: "Clear host filter" }));
  fireEvent.change(within(region).getByRole("searchbox", { name: "Search sessions" }), {
    target: { value: "Core App" },
  });
  expect(
    within(region).queryByRole("button", { name: "Session details: Quiet idle session" }),
  ).toBeNull();
});

it("fetches S9 /v1/me/tasks/by-session only when a session detail is opened and renders bound tasks with paging", async () => {
  const native: BoardSession[] = [
    {
      id: "sess-a",
      title: "Active work",
      status: "running",
      agent_id: "codex",
      host_id: "h-main",
      updated_at: now / 1000 - 30,
      todos: [
        { content: "Step one", status: "completed" },
        { content: "Step two", status: "in_progress" },
      ],
    },
  ];
  const boundPage1 = {
    session: "sess-a",
    entries: [
      {
        uid: "t-1",
        title: "First bound task",
        progress: "in-process",
        "omnigent.ai:source": "src",
        "omnigent.ai:key": "APP-1",
        "omnigent.ai:sessionWork": {
          firstAt: "2026-11-12T01:00:00Z",
          lastAt: "2026-11-12T03:30:00Z",
        },
      },
    ],
    cursor: "next-page-token",
  };
  const boundPage2 = {
    session: "sess-a",
    entries: [
      {
        uid: "t-2",
        title: "Second bound task",
        progress: "completed",
        "omnigent.ai:source": "src",
        "omnigent.ai:sessionWork": {
          firstAt: "2026-11-11T01:00:00Z",
          lastAt: "2026-11-11T03:00:00Z",
        },
      },
    ],
  };
  mount([], native, {
    bySession: (path) => (path.includes("cursor=next-page-token") ? boundPage2 : boundPage1),
  });
  expect(fetcher.mock.calls.some(([url]) => String(url).includes("/v1/me/tasks/by-session"))).toBe(
    false,
  );
  fireEvent.click(screen.getByRole("button", { name: "Session details: Active work" }));
  const side = screen.getByRole("complementary", { name: "Selected item details" });
  expect(await within(side).findByText("First bound task")).toBeTruthy();
  expect(within(side).getByText("APP-1")).toBeTruthy();
  expect(within(side).getByText("Step one")).toBeTruthy();
  expect(within(side).getByText("Step two")).toBeTruthy();
  fireEvent.click(within(side).getByRole("button", { name: "Load more tasks" }));
  expect(await within(side).findByText("Second bound task")).toBeTruthy();
});

it("moves detail-only archived transitions out of running scope and lets newer list observations restore them", async () => {
  const list = [
    { id: "transition", title: "Transition", status: "running", updated_at: now / 1000 },
  ];
  const detail = { ...list[0], archived: true, archived_at: now / 1000 };
  const { container, updateSessions } = mount([], list, { details: [detail] });
  await waitFor(() => expect(container.querySelectorAll(".tb-s2-family")).toHaveLength(0));
  fireEvent.click(screen.getByRole("button", { name: /All/ }));
  expect(container.querySelectorAll('[data-session-id="transition"].state-archived')).toHaveLength(
    1,
  );
  updateSessions([{ ...list[0], updated_at: now / 1000 + 10 }]);
  fireEvent.click(screen.getByRole("button", { name: /Running/ }));
  expect(container.querySelectorAll('[data-session-id="transition"].state-running')).toHaveLength(
    1,
  );
});

it("reorders a newly waiting child from refreshed detail without fetching children on page 2", async () => {
  const list: BoardSession[] = [
    { id: "root", title: "Root", status: "running", updated_at: now / 1000 },
    {
      id: "one",
      title: "First",
      status: "running",
      parent_session_id: "root",
      updated_at: now / 1000 - 1,
    },
    {
      id: "two",
      title: "Second",
      status: "running",
      parent_session_id: "root",
      updated_at: now / 1000 - 2,
    },
    ...Array.from({ length: 8 }, (_, index) => ({
      id: `later-${index}`,
      title: `Later ${index}`,
      status: "running",
      parent_session_id: "root",
      updated_at: now / 1000 - 10 - index,
    })),
  ];
  const { container, client } = mount([], list);
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(9));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  await act(async () =>
    client.setQueryData(["taskBoard", "session", "two"], {
      ...list[2],
      status: "waiting",
      need: "Approve the next step",
    }),
  );
  await waitFor(() =>
    expect(container.querySelector(".tb-session-line.child")?.getAttribute("data-session-id")).toBe(
      "two",
    ),
  );
  expect(fetcher.mock.calls.some(([path]) => String(path).includes("later-7"))).toBe(false);
});

it("keeps source-only tools and durations at the retained snapshot clock while native rows stay live", () => {
  const snapshot = new Date(now - 3600_000).toISOString();
  const supplied = task([
    session("cached", {
      idleSeconds: undefined,
      lastActivityAt: new Date(now - 3600_000 - 1250_000).toISOString(),
      tool: {
        id: "run",
        name: "test",
        label: "Tests",
        startedAt: new Date(now - 3600_000 - 60_000).toISOString(),
        limitSeconds: 120,
      },
    }),
  ]);
  const sourceCaches: Record<string, SourceCache> = {
    source: {
      pin: { sourceGeneration: "generation", id: "snapshot", asOf: snapshot, phase: "published" },
      display: { version: 1, asOf: snapshot, timeZone: "UTC" },
      tasks: [supplied],
      history: [],
      counts: [],
    },
  };
  const native = {
    id: "live",
    status: "running",
    updated_at: now / 1000,
    running_since: now / 1000 - 600,
  };
  const { container } = mount([supplied], [native], { sourceCaches });
  const cached = screen.getByRole("button", { name: "Session details: cached" });
  expect(cached.classList.contains("state-running")).toBe(true);
  expect(
    container
      .querySelector('.tb-session-line[data-session-id="live"]')
      ?.classList.contains("state-running"),
  ).toBe(true);
  const rows = boardSessionRows(
    [supplied],
    [{ ...native, id: "cached", updated_at: (now - 1300_000) / 1000 }],
    sourceCaches,
  );
  expect(rows[0].asOf).toBeUndefined();
  expect(sessionGroups(rows, asOf)[0].root.session.tool).toBeUndefined();
});

it("opens session detail card in the side panel, links to in-board tasks, shows hot context, and returns focus on close", async () => {
  const source = task([
    session("external", {
      next: "Verify the recovery path",
      context: 0.9,
      cost: { amount: 1.234, kind: "estimate", sourceLabel: "Transcript" },
    }),
  ]);
  const native = [{ id: "native", title: "Native row", status: "running", updated_at: now / 1000 }];
  mount([source], native);
  const row = screen.getByRole("button", { name: "Session details: external" });
  fireEvent.click(row);
  const side = screen.getByRole("complementary", { name: "Selected item details" });
  expect(await within(side).findByText("Verify the recovery path")).toBeTruthy();
  expect(side.querySelector(".tb-sd-context-bar b.hot")).toBeTruthy();
  expect(within(side).getByText("$1.23")).toBeTruthy();
  // Clicking the bound task navigates to the task detail card
  fireEvent.click(within(side).getByRole("button", { name: /Linked task/ }));
  expect(await within(side).findByRole("region", { name: "Details: Linked task" })).toBeTruthy();
  fireEvent.click(within(side).getByRole("button", { name: "Close details panel" }));
  expect(document.activeElement).toBe(row);

  // Native session detail includes Open session link
  fireEvent.click(screen.getByRole("button", { name: "Session details: Native row" }));
  const reopened = screen.getByRole("complementary", { name: "Selected item details" });
  const openLink = await within(reopened).findByRole("link", { name: "Open session" });
  expect(openLink.getAttribute("href")).toBe("/c/native");
});

it("joins only explicit source/task ids and preserves supplied identity, steps and estimated cost", () => {
  const supplied = session("native", {
    now: "Source work",
    need: "Old need",
    steps: [],
    cost: { amount: 1.234, kind: "estimate", sourceLabel: "Token transcript" },
  });
  const other = { ...task([]), "omnigent.ai:source": "other", title: "Wrong task" };
  const rows = boardSessionRows(
    [task([supplied]), other],
    [
      {
        id: "native",
        status: "idle",
        title: "Native title",
        updated_at: now / 1000,
        total_cost_usd: 99,
        todos: [{ content: "Native step", status: "completed" }],
      },
    ],
  );
  expect(rows).toHaveLength(1);
  expect(rows[0].task?.title).toBe("Linked task");
  expect(rows[0].session).toMatchObject({
    label: "native",
    now: "Source work",
    status: "idle",
    steps: [],
    cost: { amount: 1.234, kind: "estimate" },
  });
  expect(rows[0].session.need).toBeUndefined();
  const missing = boardSessionRows(
    [task([session("external", { task: { source: "missing", uid: "task" } })])],
    [],
  );
  expect(missing[0].task).toBeUndefined();
});

it("preserves mother/peer order and ranks children while retaining orphans and cycles", () => {
  const sessions = [
    session("root"),
    session("idle", { role: "child", parentId: "root", status: "idle" }),
    session("running", { role: "child", parentId: "root" }),
    session("waiting", { role: "child", parentId: "root", need: "Approval" }),
    session("orphan", { role: "child", parentId: "absent" }),
    session("cycle-a", { role: "child", parentId: "cycle-b" }),
    session("cycle-b", { role: "child", parentId: "cycle-a" }),
  ];
  const groups = sessionGroups(boardSessionRows([task(sessions)], []), asOf);
  expect(groups[0].root.session.id).toBe("root");
  expect(groups[0].children.map(({ row }) => row.session.id)).toEqual([
    "waiting",
    "running",
    "idle",
  ]);
  expect(
    groups
      .flatMap((group) => [group.root, ...group.children.map(({ row }) => row)])
      .map((row) => row.session.id)
      .sort(),
  ).toEqual(sessions.map((row) => row.id).sort());
});

it("shows only local-today archives, with no guessed time for unknown archives", () => {
  const rows = boardSessionRows(
    [
      task([
        session("today", { status: "archived", archivedAt: asOf }),
        session("old", { status: "archived", archivedAt: "2020-01-01T00:00:00Z" }),
        session("unknown", { status: "archived" }),
      ]),
    ],
    [],
  );
  expect(archivedToday(rows, now).map((row) => row.session.id)).toEqual(["today"]);
});

it("selects seven non-commit events and three eligible quotes by their supplied task refs", () => {
  const source = task([]),
    display = source["omnigent.ai:sourceDisplay"]!;
  display.events = Array.from({ length: 10 }, (_, index) => ({
    id: `event-${index}`,
    task: { source: "source", uid: "task" },
    kind: index === 9 ? "commit" : "start",
    at: new Date(now + index * 1000).toISOString(),
  }));
  display.quotes = Array.from({ length: 6 }, (_, index) => ({
    id: `quote-${index}`,
    task: { source: "source", uid: "task" },
    text:
      index === 4 ? "Recommended decision from external source" : `A decision long enough ${index}`,
    showInSummary: index === 5 ? false : undefined,
    date: `2026-11-0${index + 1}`,
  }));
  const facts = recentSessionFacts([source]);
  expect(facts.events.map(({ event }) => event.id)).toEqual([
    "event-8",
    "event-7",
    "event-6",
    "event-5",
    "event-4",
    "event-3",
    "event-2",
  ]);
  expect(facts.quotes.map(({ quote }) => quote.id)).toEqual(["quote-4", "quote-3", "quote-2"]);
});

it("pages 20 families per page and 8 children per family", () => {
  const supplied = [
    ...Array.from({ length: 22 }, (_, index) => session(`root-${index}`)),
    ...Array.from({ length: 9 }, (_, index) =>
      session(`child-${index}`, { role: "child", parentId: "root-0" }),
    ),
  ];
  mount([task(supplied)]);
  const region = screen.getByRole("region", { name: "Sessions" });
  expect(region.querySelectorAll(".tb-session-line.root")).toHaveLength(20);
  const group = within(region.querySelector('[data-session-group="root-0"]')! as HTMLElement);
  expect(group.getAllByRole("button", { name: /Session details: child-/ })).toHaveLength(8);
  fireEvent.click(group.getByRole("button", { name: "Next page" }));
  expect(group.getByRole("button", { name: "Session details: child-8" })).toBeTruthy();
});
