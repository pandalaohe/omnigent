import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { isMovingState, isStoppedState } from "./taskBoardLiveness";
import { sessionIdForPanel, TaskBoardSessionDetail, TaskBoardSessions } from "./TaskBoardSessions";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { TaskBoardDetail } from "./TaskBoardDetail";
import { taskIdentity } from "./taskBoardData";
import {
  boardSessionRows,
  clipDisplayColumns,
  mergeBoardSessionDetail,
  sessionFamilyView,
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
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: fetcher,
  getCurrentUserId: () => "viewer",
  subscribeIdentity: () => () => {},
}));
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
    bySessionResponse?: (path: string) => Response;
  } = {},
) {
  vi.spyOn(Date, "now").mockReturnValue(now);
  fetcher.mockImplementation(async (path: string) => {
    if (path.startsWith("/v1/me/tasks/by-session")) {
      if (options.bySessionResponse) return options.bySessionResponse(path);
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
        pending_approval_ids: [],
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
      pending_approval_ids: [],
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
    replyTier: true,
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
  // S9 reverse-index tasks alone must not invent a header Resume CTA for an unattached session.
  expect(within(side).queryByRole("button", { name: "Resume in a new session" })).toBeNull();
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
  const details = [...list];
  const { container, client } = mount([], list, { details });
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(9));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  details[2] = { ...list[2], status: "waiting", need: "Approve the next step" };
  await act(async () => {
    await client.refetchQueries({ queryKey: ["taskBoard", "session", "two"], type: "active" });
  });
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
  expect(
    sessionFamilyView(rows, asOf, {
      scope: "all",
      query: "",
      hostFilter: "",
      sort: "recent",
      projectNames: new Map(),
      hostLabels: new Map(),
    }).families[0].root.session.tool,
  ).toBeUndefined();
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
  const { families } = sessionFamilyView(boardSessionRows([task(sessions)], []), asOf, {
    scope: "all",
    query: "",
    hostFilter: "",
    sort: "recent",
    projectNames: new Map(),
    hostLabels: new Map(),
  });
  expect(families[0].root.session.id).toBe("root");
  expect(families[0].children.map(({ row }) => row.session.id)).toEqual([
    "waiting",
    "running",
    "idle",
  ]);
  expect(
    families
      .flatMap((group) => [group.root, ...group.children.map(({ row }) => row)])
      .map((row) => row.session.id)
      .sort(),
  ).toEqual(sessions.map((row) => row.id).sort());
});

it("carries offered-to-parent cards from detail when pending_approval_ids is empty without promoting to Waiting on me", async () => {
  const listRow: BoardSession = {
    id: "child-offered",
    title: "Offered child",
    status: "running",
    parent_session_id: "mother",
    updated_at: now / 1000 - 10,
    pending_approval_ids: [],
    pending_elicitations_count: 1,
  };
  const detailRow: BoardSession = {
    ...listRow,
    pending_elicitations: [
      {
        elicitation_id: "e-off",
        params: {
          message: "Ask mother first",
          triage: {
            offer_id: "off-1",
            root_session_id: "mother",
            mode: "answer",
            state: "offered",
          },
        },
      },
    ],
  };
  const merged = mergeBoardSessionDetail(listRow, detailRow);
  expect(merged.pending_approval_ids).toEqual([]);
  const waiting = sessionWaitingState(boardSessionRows([], [merged])[0]);
  expect(waiting).toMatchObject({ needsMe: false, offeredToParent: true });

  const mother: BoardSession = {
    id: "mother",
    title: "Mother session",
    status: "idle",
    updated_at: now / 1000 - 20,
  };
  const { container } = mount([], [mother, listRow], { details: [mother, detailRow] });
  await waitFor(() =>
    expect(container.querySelector('[data-session-id="child-offered"]')?.textContent).toContain(
      "Parent",
    ),
  );
  const scopeGroup = screen.getByRole("group", { name: "Session scope" });
  expect(within(scopeGroup).getByRole("button", { name: /Waiting on me/ }).textContent).toContain(
    "0",
  );
});

it("keeps blind+offered cards actionable with prompt text while leaving non-blind offered cards routed to parent", () => {
  const blindCases = [
    {
      id: "child-blind-flag",
      eid: "e-blind-flag",
      msg: "Blind flag approval",
      params: {
        approval_blind: true,
        approval_advice: { source: "blind", status: "blind" },
      },
    },
    {
      id: "child-blind-source",
      eid: "e-blind-src",
      msg: "Blind source approval",
      params: {
        approval_advice: { source: "blind" },
      },
    },
    {
      id: "child-blind-status",
      eid: "e-blind-sts",
      msg: "Blind status approval",
      params: {
        approval_advice: { status: "blind" },
      },
    },
  ];
  for (const item of blindCases) {
    const blindEvent = {
      elicitation_id: item.eid,
      params: {
        message: item.msg,
        triage: {
          offer_id: `off-${item.eid}`,
          root_session_id: "mother",
          mode: "answer",
          state: "offered",
        },
        ...item.params,
      },
    };
    const indexedRow: BoardSession = {
      id: item.id,
      title: item.id,
      status: "waiting",
      parent_session_id: "mother",
      updated_at: now / 1000 - 10,
      pending_approval_ids: [item.eid],
      pending_elicitations_count: 1,
      pending_elicitations: [blindEvent],
    };
    expect(sessionWaitingState(boardSessionRows([], [indexedRow])[0])).toMatchObject({
      needsMe: true,
      kind: "card",
      offeredToParent: false,
      elicitationId: item.eid,
      questions: [{ id: item.eid, text: item.msg }],
    });

    const unindexedRow: BoardSession = {
      id: `${item.id}-unindexed`,
      title: item.id,
      status: "waiting",
      parent_session_id: "mother",
      updated_at: now / 1000 - 10,
      pending_elicitations_count: 1,
      pending_elicitations: [blindEvent],
    };
    expect(sessionWaitingState(boardSessionRows([], [unindexedRow])[0])).toMatchObject({
      needsMe: true,
      kind: "card",
      offeredToParent: false,
      elicitationId: item.eid,
      questions: [{ id: item.eid, text: item.msg }],
    });
  }

  const listControl: BoardSession = {
    id: "child-nonblind-offered",
    title: "Parent-owned child",
    status: "running",
    parent_session_id: "mother",
    updated_at: now / 1000 - 10,
    pending_approval_ids: [],
    pending_elicitations_count: 1,
  };
  const detailControl: BoardSession = {
    ...listControl,
    pending_elicitations: [
      {
        elicitation_id: "e-parent-owned",
        params: {
          message: "Ask mother first",
          triage: {
            offer_id: "off-parent",
            root_session_id: "mother",
            mode: "answer",
            state: "offered",
          },
        },
      },
    ],
  };
  const mergedControl = mergeBoardSessionDetail(listControl, detailControl);
  expect(sessionWaitingState(boardSessionRows([], [mergedControl])[0])).toMatchObject({
    needsMe: false,
    offeredToParent: true,
    questions: [],
  });
});

it("excludes disconnected sessions from Running and Waiting on me while keeping offline parents of live children", () => {
  const native: BoardSession[] = [
    {
      id: "idle-parent",
      title: "Idle parent",
      status: "idle",
      host_id: "h-mac",
      updated_at: now / 1000 - 100,
    },
    {
      id: "offline-child",
      title: "Offline child",
      status: "running",
      parent_session_id: "idle-parent",
      host_id: "h-mac",
      runner_online: false,
      updated_at: now / 1000 - 10,
    },
    {
      id: "offline-wait",
      title: "Offline waiting",
      status: "idle",
      reply_state: "needs_reply",
      host_id: "h-mac",
      hostObservation: { hostId: "h-mac", runnerOnline: false, hostOnline: true },
      updated_at: now / 1000 - 20,
    },
    {
      id: "offline-parent",
      title: "Offline parent with live child",
      status: "idle",
      host_id: "h-mac",
      runner_online: false,
      updated_at: now / 1000 - 50,
    },
    {
      id: "live-child",
      title: "Live child",
      status: "running",
      parent_session_id: "offline-parent",
      host_id: "h-mac",
      hostObservation: { hostId: "h-mac", runnerOnline: true, hostOnline: true },
      runner_online: false,
      updated_at: now / 1000 - 5,
    },
  ];
  const { container } = mount([], native);
  expect(container.querySelector('[data-session-id="idle-parent"]')).toBeNull();
  expect(container.querySelector('[data-session-id="offline-child"]')).toBeNull();
  expect(container.querySelector('[data-session-id="offline-wait"]')).toBeNull();
  expect(
    container.querySelector('[data-session-id="offline-parent"].state-disconnected'),
  ).toBeTruthy();
  expect(container.querySelector('[data-session-id="live-child"].state-running')).toBeTruthy();
  const scopeGroup = screen.getByRole("group", { name: "Session scope" });
  expect(within(scopeGroup).getByRole("button", { name: /Waiting on me/ }).textContent).toContain(
    "0",
  );
});

it("paginates dense family pages within the 24-row hydration budget so every visible row hydrates", async () => {
  const native: BoardSession[] = [];
  for (let f = 0; f < 20; f++) {
    native.push({
      id: `root-${f}`,
      title: `Root ${f}`,
      status: "running",
      updated_at: now / 1000 - f,
    });
    for (let c = 0; c < 8; c++) {
      native.push({
        id: `child-${f}-${c}`,
        title: `Child ${f}-${c}`,
        status: "running",
        parent_session_id: `root-${f}`,
        updated_at: now / 1000 - f - c,
      });
    }
  }
  const { client, container } = mount([], native);
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const renderedIds = [...container.querySelectorAll<HTMLElement>("[data-session-id]")].map(
    (el) => el.dataset.sessionId!,
  );
  const fetchedIds = new Set(
    fetcher.mock.calls
      .map(([url]) => String(url).match(/\/v1\/sessions\/([^?]+)/)?.[1])
      .filter((id): id is string => Boolean(id)),
  );
  expect(renderedIds.length).toBeGreaterThan(0);
  expect(renderedIds.length).toBeLessThanOrEqual(24);
  expect(fetchedIds.size).toBeLessThanOrEqual(24);
  for (const id of renderedIds) {
    expect(fetchedIds.has(id)).toBe(true);
  }
});

it("lets pending_approval_ids win when a cached parent offer returns to the user at equal updated_at", () => {
  const listRow: BoardSession = {
    id: "child-returned",
    title: "Returned card child",
    status: "running",
    parent_session_id: "mother",
    updated_at: now / 1000 - 10,
    pending_approval_ids: ["e-ret"],
    pending_elicitations_count: 1,
  };
  const staleDetail: BoardSession = {
    ...listRow,
    pending_elicitations: [
      {
        elicitation_id: "e-ret",
        params: {
          message: "Needs user now",
          triage: {
            offer_id: "off-ret",
            root_session_id: "mother",
            mode: "answer",
            state: "offered",
          },
        },
      },
    ],
  };
  const merged = mergeBoardSessionDetail(listRow, staleDetail);
  const waiting = sessionWaitingState(boardSessionRows([], [merged])[0]);
  expect(waiting).toMatchObject({
    needsMe: true,
    kind: "card",
    offeredToParent: false,
    elicitationId: "e-ret",
  });
});

it("respects replyTier=false in Sessions list and detail while keeping question cards actionable", () => {
  localStorage.setItem("omnigent.taskBoard.preferences.v1", JSON.stringify({ replyTier: false }));
  try {
    const native: BoardSession[] = [
      {
        id: "reply-only",
        title: "Idle reply parent",
        status: "idle",
        reply_state: "needs_reply",
        updated_at: now / 1000 - 20,
      },
      {
        id: "card-wait",
        title: "Card waiting parent",
        status: "idle",
        pending_approval_ids: ["e-card"],
        pending_elicitations_count: 1,
        updated_at: now / 1000 - 10,
      },
    ];
    const { container } = mount([], native, { replyTier: false });
    const scopeGroup = screen.getByRole("group", { name: "Session scope" });
    expect(within(scopeGroup).getByRole("button", { name: /Running/ }).textContent).toContain("1");
    expect(within(scopeGroup).getByRole("button", { name: /Waiting on me/ }).textContent).toContain(
      "1",
    );
    expect(container.querySelector('[data-session-id="reply-only"]')).toBeNull();
    expect(container.querySelector('[data-session-id="card-wait"]')?.textContent).toContain(
      "Question card",
    );

    // Switch to Online and open reply-only detail: neither row nor detail should show Waiting for reply.
    fireEvent.click(within(scopeGroup).getByRole("button", { name: /Online/ }));
    const replyRow = container.querySelector('[data-session-id="reply-only"]')!;
    expect(replyRow.textContent).not.toContain("Waiting for reply");
    fireEvent.click(screen.getByRole("button", { name: "Session details: Idle reply parent" }));
    const side = screen.getByRole("complementary", { name: "Selected item details" });
    expect(side.textContent).not.toContain("Waiting for your reply");
  } finally {
    localStorage.removeItem("omnigent.taskBoard.preferences.v1");
  }
});

it("excludes known-offline sessions from Online count and direct matches while keeping offline parents of live children", () => {
  const native: BoardSession[] = [
    {
      id: "online-idle",
      title: "Online idle",
      status: "idle",
      host_id: "h-mac",
      updated_at: now / 1000 - 10,
    },
    {
      id: "offline-solo",
      title: "Offline solo",
      status: "idle",
      host_id: "h-mac",
      runner_online: false,
      updated_at: now / 1000 - 20,
    },
    {
      id: "offline-parent",
      title: "Offline parent",
      status: "idle",
      host_id: "h-mac",
      runner_online: false,
      updated_at: now / 1000 - 30,
    },
    {
      id: "online-child",
      title: "Online child",
      status: "idle",
      parent_session_id: "offline-parent",
      host_id: "h-mac",
      hostObservation: { hostId: "h-mac", runnerOnline: true, hostOnline: true },
      updated_at: now / 1000 - 5,
    },
  ];
  const { container } = mount([], native);
  const scopeGroup = screen.getByRole("group", { name: "Session scope" });
  expect(within(scopeGroup).getByRole("button", { name: /Online/ }).textContent).toContain("2");
  fireEvent.click(within(scopeGroup).getByRole("button", { name: /Online/ }));
  expect(container.querySelector('[data-session-id="online-idle"]')).toBeTruthy();
  expect(container.querySelector('[data-session-id="offline-solo"]')).toBeNull();
  expect(container.querySelector('[data-session-id="offline-parent"]')).toBeTruthy();
  expect(container.querySelector('[data-session-id="online-child"]')).toBeTruthy();
  fireEvent.click(within(scopeGroup).getByRole("button", { name: /All/ }));
  expect(container.querySelector('[data-session-id="offline-solo"]')).toBeTruthy();
});

it("inherits parent host for native child sessions in labels and host filtering", () => {
  const native: BoardSession[] = [
    {
      id: "parent-host",
      title: "Parent on remote",
      status: "running",
      effective_host_id: "h-remote",
      updated_at: now / 1000 - 20,
    },
    {
      id: "child-no-host",
      title: "Child inheriting host",
      status: "running",
      parent_session_id: "parent-host",
      updated_at: now / 1000 - 10,
    },
    {
      id: "other-host",
      title: "Other host session",
      status: "running",
      host_id: "h-local",
      updated_at: now / 1000 - 5,
    },
  ];
  const { container } = mount([], native);
  const childRow = container.querySelector('[data-session-id="child-no-host"]')!;
  expect(childRow.textContent).toContain("h-remote");
  fireEvent.change(screen.getByRole("combobox", { name: "Filter by host" }), {
    target: { value: "h-remote" },
  });
  expect(container.querySelector('[data-session-id="child-no-host"]')).toBeTruthy();
  expect(container.querySelector('[data-session-id="other-host"]')).toBeNull();
});

it("keeps header Resume CTA tied to the explicitly attached task and supports S9 error + retry", async () => {
  const attachedTask: BoardTask = {
    uid: "attached",
    title: "Current explicit task",
    "omnigent.ai:source": "src",
    "omnigent.ai:key": "CUR-1",
    "omnigent.ai:actions": [{ kind: "new-session", label: "Resume current", prompt: "resume-cur" }],
    "omnigent.ai:sourceDisplay": {
      version: 1,
      identity: { key: "CUR-1", label: "Current explicit task", groupId: "work" },
      sessions: [
        session("sess-err", {
          task: { source: "src", uid: "attached" },
          label: "Err session",
          title: "Err session",
        }),
      ],
    },
  };
  const native: BoardSession[] = [
    {
      id: "sess-err",
      title: "Err session",
      status: "running",
      updated_at: now / 1000 - 10,
    },
  ];
  let attempt = 0;
  let page2Attempt = 0;
  mount([attachedTask], native, {
    bySessionResponse: (path) => {
      if (path.includes("cursor=page-2")) {
        page2Attempt += 1;
        if (page2Attempt === 1) {
          return Response.json({ detail: "boom" }, { status: 500 });
        }
        return Response.json({
          session: "sess-err",
          entries: [
            {
              uid: "hist-2",
              title: "Second historical task",
              progress: "completed",
              "omnigent.ai:source": "src",
            },
          ],
        });
      }
      attempt += 1;
      if (attempt === 1) {
        return Response.json({ detail: "unavailable" }, { status: 503 });
      }
      return Response.json({
        session: "sess-err",
        entries: [
          {
            uid: "hist-1",
            title: "Earlier historical task",
            progress: "completed",
            "omnigent.ai:source": "src",
            "omnigent.ai:actions": [
              { kind: "new-session", label: "Resume old", prompt: "resume-old" },
            ],
          },
        ],
        cursor: "page-2",
      });
    },
  });

  fireEvent.click(screen.getByRole("button", { name: "Session details: Err session" }));
  const side = screen.getByRole("complementary", { name: "Selected item details" });
  // First-page failure shows alert + Try again while preserving the fallback attached task.
  expect(await within(side).findByRole("alert")).toBeTruthy();
  expect(within(side).getByText("Current explicit task")).toBeTruthy();
  fireEvent.click(within(side).getByRole("button", { name: "Try again" }));
  expect(await within(side).findByText("Earlier historical task")).toBeTruthy();
  expect(within(side).queryByRole("alert")).toBeNull();

  // Header resume CTA still belongs to attachedTask ("Current explicit task"), not hist-1.
  const resumeBtn = within(side).getByRole("button", { name: "Resume in a new session" });
  expect(resumeBtn).toBeTruthy();

  // Next-page failure surfaces alert + Try again while keeping page 1 visible.
  fireEvent.click(within(side).getByRole("button", { name: "Load more tasks" }));
  expect(await within(side).findByRole("alert")).toBeTruthy();
  expect(within(side).getByText("Earlier historical task")).toBeTruthy();
  fireEvent.click(within(side).getByRole("button", { name: "Try again" }));
  expect(await within(side).findByText("Second historical task")).toBeTruthy();
  expect(within(side).queryByRole("alert")).toBeNull();
});

it("pages up to 20 standalone families per page and 8 children per family", () => {
  const standalone = Array.from({ length: 22 }, (_, index) => session(`root-${index}`));
  const { unmount } = mount([task(standalone)]);
  let region = screen.getByRole("region", { name: "Sessions" });
  expect(region.querySelectorAll(".tb-session-line.root")).toHaveLength(20);
  unmount();

  const familyWithKids = [
    session("root-0"),
    ...Array.from({ length: 9 }, (_, index) =>
      session(`child-${index}`, { role: "child", parentId: "root-0" }),
    ),
  ];
  mount([task(familyWithKids)]);
  region = screen.getByRole("region", { name: "Sessions" });
  const group = within(region.querySelector('[data-session-group="root-0"]')! as HTMLElement);
  expect(group.getAllByRole("button", { name: /Session details: child-/ })).toHaveLength(8);
  fireEvent.click(group.getByRole("button", { name: "Next page" }));
  expect(group.getByRole("button", { name: "Session details: child-8" })).toBeTruthy();
});

it("excludes running sessions without liveness on offline hosts from move scope", () => {
  const native: BoardSession[] = [
    {
      id: "sess-offline-host",
      title: "On offline host",
      status: "running",
      host_id: "h-offline",
      updated_at: now / 1000 - 10,
    },
    {
      id: "sess-online-host",
      title: "On online host",
      status: "running",
      host_id: "h-online",
      updated_at: now / 1000 - 5,
    },
  ];
  const rows = boardSessionRows([], native);
  const view = sessionFamilyView(rows, asOf, {
    scope: "move",
    query: "",
    hostFilter: "",
    sort: "recent",
    projectNames: new Map(),
    hostLabels: new Map(),
    offlineHosts: new Set(["h-offline"]),
  });
  expect(view.counts.move).toBe(1);
  expect(view.families.map((family) => family.root.session.id)).toEqual(["sess-online-host"]);
});

it("renders keep_warm native sessions without crashing and outside moving/stopped groups", () => {
  expect(isMovingState("keep_warm")).toBe(false);
  expect(isStoppedState("keep_warm")).toBe(false);
  const native: BoardSession[] = [
    {
      id: "sess-warm",
      title: "Warm session",
      status: "idle",
      liveness: "keep_warm",
      host_online: true,
      updated_at: now / 1000 - 10,
    },
  ];
  mount([], native);
  const region = screen.getByRole("region", { name: "Sessions" });
  expect(within(region).queryByText("Warm session")).toBeNull();
  const scopeGroup = within(region).getByRole("group", { name: "Session scope" });
  fireEvent.click(within(scopeGroup).getByRole("button", { name: /All/ }));
  expect(within(region).getByText("Warm session")).toBeTruthy();
  expect(within(region).getByText("Kept warm")).toBeTruthy();
});
