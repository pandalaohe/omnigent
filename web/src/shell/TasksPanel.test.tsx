import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import type * as UseSavedWorkflowsModule from "@/hooks/useSavedWorkflows";
import type * as UseSessionJournalModule from "@/hooks/useSessionJournal";
import type * as SidebarDataModule from "@/hooks/useSidebarData";
import type * as CapabilitiesModule from "@/lib/CapabilitiesContext";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { FullscreenIcon } from "@/components/ai-elements/MermaidBlock";
import { type ChildSessionInfo, useChildSessions } from "@/hooks/useChildSessions";
import {
  type ReloadedWorkflows,
  type SavedWorkflow,
  useSavedWorkflows,
} from "@/hooks/useSavedWorkflows";
import { type SessionJournalView, useSessionJournal } from "@/hooks/useSessionJournal";
import { useSessionTasks } from "@/hooks/useSessionTasks";
import { useOptionalLoadedConversations } from "@/hooks/useSidebarData";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { absoluteTime, formatMessageTimestamp } from "@/lib/relativeTime";
import * as workBlocks from "@/lib/workBlocks";
import type { JournalEntry, StepProgress } from "@/lib/sessionJournal";
import type { ConversationState } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { type MessageReceipt, trackPlanStop, usePlanStops } from "@/store/planStops";
import {
  openTasksTab,
  registerContinuePlan,
  registerSaveWorkflow,
  registerStartWorkflow,
  registerStopWork,
  registerTaskAction,
  registerTaskReceipt,
  useSessionTasksActions,
} from "@/store/sessionTasksActions";
import { journalEntry, journalPlan } from "@/test/journalFixtures";
import { conversation, conversationPage } from "@/test/sidebarMockHelpers";
import { TasksPanel, type TaskMenuAction } from "./TasksPanel";

// The graph has its own tests (React Flow runs out of memory in jsdom); here the
// full-screen view lists the steps it draws, where each task stands, and its ⋯ action.
vi.mock("@/components/workflows/WorkflowStepsGraph", () => ({
  WorkflowGraphOverlay: (props: {
    title: string;
    steps: readonly { id: string; depends_on: string[] }[];
    progress?: StepProgress[];
    menuActionFor?: (item: StepProgress) => TaskMenuAction | undefined;
    onClose: () => void;
  }) => (
    <div
      data-testid="workflow-graph-overlay"
      data-title={props.title}
      data-steps={props.steps.map((step) => `${step.id}<${step.depends_on.join("+")}`).join(" ")}
    >
      {props.progress?.map((item) => `${item.step.id}:${item.state}`).join(" ")}
      {props.progress?.map((item) => {
        const menuAction = props.menuActionFor?.(item);
        return (
          menuAction && (
            <button key={item.step.id} type="button" onClick={menuAction.onSelect}>
              {`${menuAction.action} ${item.step.id}`}
            </button>
          )
        );
      })}
      <button type="button" onClick={props.onClose}>
        Close graph
      </button>
    </div>
  ),
}));
vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: vi.fn(),
}));
vi.mock("@/hooks/useSavedWorkflows", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSavedWorkflowsModule>()),
  useSavedWorkflows: vi.fn(),
}));
vi.mock("@/hooks/useSessionJournal", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionJournalModule>()),
  useSessionJournal: vi.fn(),
}));
vi.mock("@/hooks/useSidebarData", async (importOriginal) => {
  const loadedPages = vi.fn();
  return {
    ...(await importOriginal<typeof SidebarDataModule>()),
    useOptionalLoadedConversations: loadedPages,
    ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(() => loadedPages()),
  };
});
vi.mock("@/lib/CapabilitiesContext", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  useServerInfo: vi.fn(),
}));

const RUN = "0b6c5f0d8a7e4c3b9a1d2e3f4a5b6c7d";

function showJournal(entries: JournalEntry[], extra = {}) {
  const view: SessionJournalView = {
    entries,
    isLoading: false,
    error: null,
    hasOlder: false,
    loadingOlder: false,
    loadOlder: vi.fn(),
    retry: vi.fn(),
    ...extra,
  };
  vi.mocked(useSessionJournal).mockReturnValue(view);
  return view;
}

function status(position: number, step: string, value: string, text?: string, run?: string) {
  return journalEntry(position, {
    kind: "status",
    step,
    created_at: Math.floor(Date.now() / 1000) - 7200 + position * 60,
    scheduled_task_run_id: run ?? null,
    content: { status: value, text: text ?? null },
  });
}

/** Shows the URL's search string, where a task's click asks the chat for its marker. */
function SearchProbe() {
  const location = useLocation();
  return (
    <output data-testid="search" data-pathname={location.pathname}>
      {location.search}
    </output>
  );
}

function renderPanel(
  onStartWorkflow?: () => void,
  onShowInChat?: () => void,
  initialEntry = "/c/conv",
) {
  return render(
    <>
      <TasksPanel
        conversationId="conv"
        active
        onStartWorkflow={onStartWorkflow}
        onShowInChat={onShowInChat}
      />
      <SearchProbe />
    </>,
    {
      wrapper: ({ children }) => (
        <MemoryRouter initialEntries={[initialEntry]}>{children}</MemoryRouter>
      ),
    },
  );
}

/** The session's live state: whether it works, and the agent's own task list. */
function setSession(state: Partial<ConversationState>) {
  act(() => conversationRegistry.acquire("conv").setState(state));
}

beforeEach(() => {
  vi.mocked(useOptionalLoadedConversations).mockReturnValue(undefined);
  vi.mocked(useChildSessions).mockReturnValue({ children: [] } as never);
  vi.mocked(useServerInfo).mockReturnValue({
    session_journal: true,
    features: { workflows: true },
  } as never);
  vi.mocked(useSavedWorkflows).mockReturnValue({
    workflows: [],
    isLoading: false,
    isError: false,
    refresh: vi.fn(),
    reload: vi.fn().mockResolvedValue({ workflows: [], hasMore: false, failed: false }),
    pagination: { hasMore: false, loadingMore: false, loadMore: vi.fn() },
  });
  conversationRegistry
    .acquire("conv")
    .setState({ sessionStatus: "idle", todos: [], backgroundTaskCount: 0 });
});

afterEach(() => {
  cleanup();
  conversationRegistry.clear();
});

describe("TasksPanel", () => {
  it("reads work groups only when active and when the plan or status changes", async () => {
    const read = vi.spyOn(workBlocks, "fetchWorkBlocks").mockRejectedValue(new Error("Offline"));
    onTestFinished(() => {
      read.mockRestore();
    });
    const plan = journalPlan(0, ["build"]);
    plan.content.work_blocks_v1 = [
      { block_id: "a", title: "Build", kind: "delivery", steps: ["build"] },
    ];
    const panel = (active: boolean) => (
      <MemoryRouter>
        <TasksPanel conversationId="conv" active={active} />
      </MemoryRouter>
    );
    showJournal([plan]);
    const ui = render(panel(false));
    fireEvent(window, new Event("online"));
    expect(read).not.toHaveBeenCalled();
    ui.rerender(panel(true));
    await screen.findByText("Source unavailable");
    showJournal([plan, journalEntry(1)]);
    ui.rerender(panel(true));
    expect(read).toHaveBeenCalledTimes(1);
    showJournal([plan, journalEntry(1), status(2, "build", "started")]);
    ui.rerender(panel(true));
    await screen.findByText("Source unavailable");
    expect(read).toHaveBeenCalledTimes(2);
    ui.rerender(panel(false));
    fireEvent(window, new Event("online"));
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("folds only completed plan steps, resets on band changes and keeps large plans unfinished first", () => {
    const steps = Array.from({ length: 60 }, (_, index): [string] => [`task-${index}`]);
    const plan = (size: number) =>
      showJournal([
        journalPlan(0, ...steps.slice(0, size)),
        status(1, "task-0", "done"),
        status(2, "task-1", "failed"),
      ]);
    plan(8);
    const { rerender } = renderPanel();
    const resize = (size: number) => {
      plan(size);
      rerender(<TasksPanel conversationId="conv" active />);
    };
    const order = () => screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId);
    expect(order()).toHaveLength(8);
    resize(9);
    expect(order()).toHaveLength(8);
    fireEvent.click(screen.getByText("Show completed (1)"));
    expect(order()[0]).toBe("task-1");
    expect(order().at(-1)).toBe("task-0");
    resize(8);
    expect(screen.queryByRole("button", { name: /Show completed|Hide completed/ })).toBeNull();
    resize(50);
    expect(order()).toHaveLength(49);
    expect(screen.getByTestId("tasks-summary")).toHaveTextContent("1 / 50 completed");
    resize(51);
    expect(screen.getByTestId("tasks-summary")).toHaveTextContent("Unfinished 50");
    resize(60);
    expect(screen.getByTestId("tasks-summary")).toHaveTextContent("Unfinished 59");
    expect(order()[0]).toBe("task-1");
    fireEvent.click(screen.getByText("Completed (1)"));
    expect(order().at(-1)).toBe("task-0");
  });

  it("pins only an exact own workflow question and drops its action on accepted response", () => {
    showJournal([journalPlan(0, ["first"], ["review"]), status(10, "review", "needs_input")]);
    const question = {
      type: "elicitation",
      phase: "workflow_request_input",
      elicitationId: "card",
      status: "pending",
      journalStep: "review",
      journalEntryId: "e10",
    };
    const bind = (extra: object) =>
      setSession({
        blocks: [{ ...question, ...extra }] as unknown as ConversationState["blocks"],
        loadingConversation: false,
      });
    bind({ journalEntryId: "old" });
    renderPanel();
    const first = () => screen.getAllByTestId("tasks-row")[0]!;
    expect(first().dataset.stepId).toBe("first");
    bind({ targetSessionId: "child" });
    expect(first().dataset.stepId).toBe("first");
    bind({});
    expect(first().dataset.stepId).toBe("review");
    fireEvent.click(within(first()).getByTestId("tasks-row-show-in-chat"));
    expect(screen.getByTestId("search").textContent).toContain("message=card");
    bind({ status: "responded", response: { action: "accept" } });
    expect(within(first()).getByText("Awaiting verification")).toBeTruthy();
    expect(screen.queryByText("I've handled this")).toBeNull();
  });

  it("retries a manual report with one stable ID and keeps reply-only actions out of receipts", async () => {
    const wait = status(21, "manual", "needs_input");
    Object.assign(wait.content, { user_action: "manual_receipt", message_id: "original" });
    const reply = status(22, "reply", "needs_input");
    Object.assign(reply.content, { user_action: "reply_only" });
    showJournal([journalPlan(0, ["first"], ["manual"], ["reply"]), wait, reply]);
    const send = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    const view = renderPanel();
    expect(screen.queryByText("I've handled this")).toBeNull();
    let withdraw!: () => void;
    act(() => {
      withdraw = registerTaskReceipt("conv", send);
    });
    onTestFinished(() => act(withdraw));
    const [manual, replyOnly] = screen.getAllByTestId("tasks-row");
    expect(manual!.dataset.stepId).toBe("manual");
    expect(replyOnly!.dataset.stepId).toBe("reply");
    fireEvent.click(within(manual!).getByTestId("tasks-row-show-in-chat"));
    expect(screen.getByTestId("search").textContent).toContain("message=original");
    fireEvent.click(screen.getByText("I've handled this"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Send failed");
    fireEvent.click(screen.getByText("I've handled this"));
    expect(await screen.findByText("Awaiting verification")).toBeTruthy();
    expect(send.mock.calls[0]).toEqual([
      expect.stringContaining("recheck_of=e21"),
      expect.stringMatching(/^[0-9a-f]{32}$/),
    ]);
    expect(send.mock.calls[1]).toEqual(send.mock.calls[0]);
    showJournal([
      journalPlan(0, ["first"], ["manual"], ["reply"]),
      wait,
      reply,
      status(23, "manual", "done"),
    ]);
    view.rerender(<TasksPanel conversationId="conv" active />);
    expect(screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId)).toEqual([
      "reply",
      "first",
      "manual",
    ]);
  });
  it("says where tasks come from, and links to starting a workflow when the composer can", async () => {
    showJournal([]);
    renderPanel();
    expect(screen.getByText("No tasks yet")).toBeTruthy();
    expect(screen.getByText("Tasks show up here when the agent makes a to-do list.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "run a workflow" })).toBeNull();
    cleanup();

    const start = vi.fn();
    const closeDrawer = vi.fn();
    const withdraw = registerStartWorkflow("conv", start);
    try {
      renderPanel(closeDrawer);
      expect(screen.getByText(/to-do list or you/).textContent).toBe(
        "Tasks show up here when the agent makes a to-do list or you run a workflow.",
      );
      fireEvent.pointerDown(screen.getByRole("button", { name: "run a workflow" }), { button: 0 });
      await waitFor(() => expect(start).toHaveBeenCalled());
      expect(closeDrawer).toHaveBeenCalled();
    } finally {
      act(withdraw);
    }
  });

  it("offers the saved workflows to run, or a new one, as the composer's Run a workflow does", async () => {
    showJournal([]);
    const triage = {
      id: "a".repeat(32),
      name: "Triage flaky tests",
      description: "Finds and fixes flaky tests.",
    };
    const draft = {
      id: "b".repeat(32),
      name: "Unfinished workflow",
      description: "Still planning.",
      is_draft: true,
    };
    const refresh = vi.fn();
    vi.mocked(useSavedWorkflows).mockReturnValue({
      workflows: [triage, draft],
      isLoading: false,
      isError: false,
      refresh,
      reload: vi.fn(),
      pagination: { hasMore: false, loadingMore: false, loadMore: vi.fn() },
    });
    // The phone's drawer closes before the dialog opens over the chat.
    const calls: string[] = [];
    const start = vi.fn(() => void calls.push("start"));
    const closeDrawer = vi.fn(() => void calls.push("close drawer"));
    const withdraw = registerStartWorkflow("conv", start);
    try {
      renderPanel(closeDrawer);
      const link = screen.getByRole("button", { name: "run a workflow" });
      fireEvent.pointerDown(link, { button: 0 });
      expect(
        screen.queryAllByTestId("composer-saved-workflow").map((row) => row.textContent),
      ).toEqual(["Triage flaky testsFinds and fixes flaky tests."]);
      // A workflow saved since the list last loaded shows up.
      expect(refresh).toHaveBeenCalled();
      fireEvent.click(screen.getByTestId("composer-saved-workflow"));
      await waitFor(() => expect(start).toHaveBeenCalledWith("", triage));
      expect(closeDrawer).toHaveBeenCalledOnce();

      fireEvent.pointerDown(link, { button: 0 });
      fireEvent.change(screen.getByLabelText("Search workflows"), {
        target: { value: "Bump deps" },
      });
      fireEvent.click(screen.getByTestId("composer-describe-workflow"));
      await waitFor(() => expect(start).toHaveBeenLastCalledWith("Bump deps"));
      expect(calls).toEqual(["close drawer", "start", "close drawer", "start"]);
    } finally {
      act(withdraw);
    }
  });

  it.each([
    ["no workflow to run", []],
    ["a workflow to run", [{ id: "a".repeat(32), name: "Triage flaky tests", description: "" }]],
  ])(
    "opens nothing in the next session when a check that finds %s ends after a switch",
    async (_label, found) => {
      showJournal([]);
      let finishReload: (result: ReloadedWorkflows) => void = () => undefined;
      const savedWorkflows = (workflows: SavedWorkflow[]) => ({
        workflows,
        isLoading: false,
        isError: false,
        refresh: vi.fn(),
        reload: () =>
          new Promise<ReloadedWorkflows>((resolve) => {
            finishReload = resolve;
          }),
        pagination: { hasMore: false, loadingMore: false, loadMore: vi.fn() },
      });
      vi.mocked(useSavedWorkflows).mockReturnValue(savedWorkflows([]));
      const startHere = vi.fn();
      const startNext = vi.fn();
      const withdrawHere = registerStartWorkflow("conv", startHere);
      const withdrawNext = registerStartWorkflow("next", startNext);
      const panel = (conversationId: string) => (
        <MemoryRouter>
          <TasksPanel conversationId={conversationId} active />
        </MemoryRouter>
      );
      try {
        const { rerender } = render(panel("conv"));
        fireEvent.pointerDown(screen.getByRole("button", { name: "run a workflow" }), {
          button: 0,
        });
        rerender(panel("next"));

        // The check ends in the next session, with the list then holding what it found.
        vi.mocked(useSavedWorkflows).mockReturnValue(savedWorkflows(found));
        await act(async () => finishReload({ workflows: found, hasMore: false, failed: false }));
        rerender(panel("next"));

        expect(screen.queryByTestId("composer-workflow-picker")).toBeNull();
        expect(startHere).not.toHaveBeenCalled();
        expect(startNext).not.toHaveBeenCalled();
        expect(screen.getByRole("button", { name: "run a workflow" })).toBeInTheDocument();
      } finally {
        act(withdrawHere);
        act(withdrawNext);
      }
    },
  );

  it("shows the agent's own task list when the session has no plan", () => {
    showJournal([]);
    setSession({
      sessionStatus: "running",
      blocks: [
        {
          type: "native_tool",
          ctx: {
            agent: null,
            depth: 0,
            turn: 0,
            timestamp: 0,
            responseId: "turn",
            itemId: "marker",
          },
          toolType: "subagent_activity",
          label: "Started Document it",
          data: {
            type: "resource_event",
            event_type: "session.journal.task",
            resource_type: "journal",
            resource_id: "task-2",
            resource: { name: "Document it", status: "started", native: true },
          },
        },
      ],
      todos: [
        { content: "Add the flag", status: "completed", activeForm: "Adding the flag" },
        { content: "Document it", status: "in_progress", activeForm: "Documenting it" },
        { content: "Run the tests", status: "pending", activeForm: "Running the tests" },
      ],
    });
    renderPanel();
    const rows = screen.getAllByTestId("tasks-row");
    expect(rows.map((row) => row.dataset.state)).toEqual(["done", "running", "waiting"]);
    expect(rows[1].textContent).toContain("Documenting it");
    // Their rows have no history to open, and nothing waits on another. A
    // started one links to its marker in the chat; one not started yet doesn't.
    expect(within(rows[1]).queryByTestId("tasks-row-history")).toBeNull();
    expect(within(rows[1]).getByTestId("tasks-row-show-in-chat")).toBeTruthy();
    expect(within(rows[2]).queryByRole("button")).toBeNull();
    // The list says nothing about what waits on what, so its strip's gaps mean nothing either.
    expect(screen.getByTestId("tasks-progress").dataset.links).toBeUndefined();
    const waitingGlyph = within(rows[2]).getByRole("img", { name: "Not started" });
    expect(waitingGlyph.textContent).toBe("");
    expect(waitingGlyph).toHaveAttribute("title", "Not started");
    expect(screen.getByTestId("tasks-summary").textContent).toBe("1 / 3 completed");
    expect(screen.queryByTestId("tasks-plan-name")).toBeNull();

    setSession({ sessionStatus: "idle" });
    expect(screen.getAllByTestId("tasks-row")[1].dataset.state).toBe("stopped");
  });

  it("shows the plan instead of the agent's own list once the session has one", () => {
    showJournal([journalPlan(0, ["profile"], ["ship", ["profile"]])]);
    setSession({ todos: [{ content: "Scratch item", status: "pending", activeForm: "" }] });
    renderPanel();
    expect(screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId)).toEqual([
      "profile",
      "ship",
    ]);
    expect(screen.queryByText("Scratch item")).toBeNull();
  });

  it.each([true, false, undefined])(
    "preserves the agent's own list without a journal on workflows=%s",
    (workflows) => {
      vi.mocked(useServerInfo).mockReturnValue({
        session_journal: false,
        features: workflows === undefined ? {} : { workflows },
      } as never);
      showJournal([journalPlan(0, ["profile"])]);
      setSession({
        todos: [
          { content: "Only item", status: "pending", activeForm: "" },
          { content: "Started item", status: "in_progress", activeForm: "Working" },
          { content: "Finished item", status: "completed", activeForm: "" },
        ],
      });
      renderPanel();
      expect(screen.getAllByTestId("tasks-row")[0]).toHaveTextContent("Only item");
      expect(screen.queryAllByTestId("tasks-row-show-in-chat")).toHaveLength(0);
      expect(vi.mocked(useSessionJournal)).toHaveBeenLastCalledWith("conv", false);
    },
  );

  it("lists the plan's steps in order, each once, with where it stands", () => {
    showJournal([
      journalPlan(
        0,
        ["baseline"],
        ["batch", ["baseline"]],
        ["pool", ["batch"]],
        ["tests", ["pool"]],
        ["ship", ["tests"]],
      ),
      status(1, "baseline", "started"),
      status(2, "baseline", "done", "p95 434 ms"),
      status(3, "batch", "started"),
      status(4, "batch", "done", "Kept: -9%"),
      status(5, "pool", "failed", "Reverted"),
      status(6, "tests", "needs_input", "The test database is down: wait, or skip it?"),
    ]);
    renderPanel();
    const steps = screen.getAllByTestId("tasks-row");
    expect(steps.map((step) => step.dataset.state)).toEqual([
      "done",
      "done",
      "failed",
      "needs_input",
      "waiting",
    ]);
    expect(steps[0].textContent).toContain("p95 434 ms");
    expect(steps[3].textContent).toContain("Waiting for you");
    expect(steps[3].textContent).toContain("The test database is down: wait, or skip it?");
    const waitingGlyph = within(steps[4]).getByRole("img", { name: "Not started" });
    expect(waitingGlyph.textContent).toBe("");
    expect(waitingGlyph).toHaveAttribute("title", "Not started");
    expect(steps[4].textContent).toContain("Waiting for tests to finish");
    // Summary counts completed steps honestly and names failed steps beside it.
    expect(screen.getByTestId("tasks-summary").textContent).toBe("2 / 5 completed");
    expect(screen.getByText("1 failed")).toBeTruthy();
  });

  it("marks every step that can start as ready, and shows on the strip what waits on what", () => {
    showJournal([
      journalPlan(
        0,
        ["profile"],
        ["batch", ["profile"]],
        ["pool", ["profile"]],
        ["ship", ["batch", "pool"]],
      ),
      status(1, "profile", "done"),
    ]);
    renderPanel();
    const steps = screen.getAllByTestId("tasks-row");
    expect(steps.map((step) => step.dataset.state)).toEqual(["done", "ready", "ready", "waiting"]);
    const readyGlyph = within(steps[1]).getByRole("img", { name: "Ready" });
    expect(readyGlyph.textContent).toBe("");
    expect(readyGlyph).toHaveAttribute("title", "Ready");
    expect(within(steps[1]).getByText("Ready to start")).toBeTruthy();
    expect(steps[3]).toHaveTextContent("Waiting for batch and pool to finish");
    expect(screen.getByTestId("tasks-progress").dataset.links).toBe("true");
    const segments = screen.getAllByTestId("tasks-progress-segment");
    // Hovering batch arcs it to profile, which it waits on, and ship, which waits on it.
    fireEvent.pointerEnter(segments[1]);
    expect(screen.getAllByTestId("tasks-progress-arc")).toHaveLength(2);
    expect(segments.map((segment) => segment.dataset.dimmed === "true")).toEqual([
      false,
      false,
      true,
      false,
    ]);
    fireEvent.pointerLeave(screen.getByTestId("tasks-progress"));
    expect(screen.queryAllByTestId("tasks-progress-arc")).toHaveLength(0);
    expect(segments.some((segment) => segment.dataset.dimmed)).toBe(false);
  });

  it("marks a plan that runs or was saved as a workflow, naming it on hover", async () => {
    const workflowId = "0123456789abcdef0123456789abcdef";
    vi.mocked(useSavedWorkflows).mockReturnValue({
      workflows: [{ id: workflowId, name: "Triage flaky tests", description: "Finds them." }],
      isLoading: false,
      isError: false,
      refresh: vi.fn(),
      reload: vi.fn(),
      pagination: { hasMore: false, loadingMore: false, loadMore: vi.fn() },
    });
    showJournal([{ ...journalPlan(0, ["explore"]), workflow_id: workflowId }]);
    renderPanel();
    const chip = screen.getByTestId("tasks-plan-workflow");
    expect(chip).toHaveTextContent("Workflow");
    expect(chip).toHaveAttribute("href", `/workflows/${workflowId}`);
    fireEvent.focus(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Saved workflow “Triage flaky tests”",
    );
    cleanup();

    // A replan names no workflow, but it keeps the run's step, so the chip stays.
    showJournal([
      { ...journalPlan(0, ["explore"]), workflow_id: workflowId },
      journalPlan(1, ["explore"], ["fix", ["explore"]]),
    ]);
    renderPanel();
    expect(screen.getByTestId("tasks-plan-workflow")).toHaveAttribute(
      "href",
      `/workflows/${workflowId}`,
    );
    cleanup();

    showJournal([journalPlan(0, ["explore"])]);
    renderPanel();
    expect(screen.getByTestId("tasks-plan-name")).toHaveTextContent("The plan");
    expect(screen.queryByTestId("tasks-plan-workflow")).toBeNull();
  });

  it("shows the workflow runs below a workflow's run after its tasks", () => {
    const workflowId = "0123456789abcdef0123456789abcdef";
    vi.mocked(useSavedWorkflows).mockReturnValue({
      workflows: [],
      isLoading: false,
      isError: false,
      refresh: vi.fn(),
      reload: vi.fn(),
      pagination: { hasMore: false, loadingMore: false, loadMore: vi.fn() },
    });
    const renderWorkflowRuns = vi.fn((id: string) => <p data-testid="workflow-runs-slot">{id}</p>);
    const renderTasks = (active = true) =>
      render(
        <TasksPanel
          conversationId="conv"
          active={active}
          renderWorkflowRuns={renderWorkflowRuns}
        />,
        { wrapper: ({ children }) => <MemoryRouter>{children}</MemoryRouter> },
      );
    showJournal([{ ...journalPlan(0, ["explore"]), workflow_id: workflowId }]);
    // A hidden panel leaves the runs out, so their list doesn't keep refreshing.
    renderTasks(false);
    expect(renderWorkflowRuns).not.toHaveBeenCalled();
    cleanup();
    renderTasks();
    const slot = screen.getByTestId("workflow-runs-slot");
    expect(slot).toHaveTextContent(workflowId);
    const lastTask = screen.getAllByTestId("tasks-row").at(-1)!;
    expect(lastTask.compareDocumentPosition(slot) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    cleanup();

    // A plan of the agent's own names no workflow, so it has no runs to list.
    renderWorkflowRuns.mockClear();
    showJournal([journalPlan(0, ["explore"])]);
    renderTasks();
    expect(renderWorkflowRuns).not.toHaveBeenCalled();
  });

  it("says on hover which task a progress segment is and where it stands", async () => {
    showJournal([
      journalPlan(0, ["profile"], ["cache", ["profile"]], ["ship", ["cache"]]),
      status(1, "profile", "done"),
    ]);
    renderPanel();
    const segments = screen.getAllByTestId("tasks-progress-segment");
    fireEvent.focus(segments[1]);
    const ready = await screen.findByTestId("tasks-progress-card");
    expect(ready).toHaveTextContent("Task 2 of 3");
    expect(ready).toHaveTextContent("cache");
    expect(ready).toHaveTextContent("Ready to start");
    // A long path or command wraps inside the card; a break-words inside would let it set
    // its line's width past the card.
    expect(ready).toHaveClass("wrap-anywhere");
    expect(ready.querySelector(".break-words")).toBeNull();
    fireEvent.blur(segments[1]);
    fireEvent.focus(segments[2]);
    await waitFor(() =>
      expect(screen.getByTestId("tasks-progress-card")).toHaveTextContent(
        "Waiting for cache to finish",
      ),
    );
  });

  it("says a task can't start when a task it waits on failed, on its row and its card", async () => {
    showJournal([
      journalPlan(0, ["fix"], ["suite", ["fix"]], ["pr", ["suite"]]),
      status(1, "fix", "failed", "Couldn't reproduce the race"),
    ]);
    renderPanel();
    const steps = screen.getAllByTestId("tasks-row");
    expect(steps.map((step) => step.dataset.state)).toEqual(["failed", "waiting", "waiting"]);
    // pr waits on fix through suite, and names fix too.
    expect(steps[1]).toHaveTextContent("Can't start · fix failed");
    expect(steps[2]).toHaveTextContent("Can't start · fix failed");
    const segments = screen.getAllByTestId("tasks-progress-segment");
    expect(segments[2].getAttribute("aria-label")).toBe("Task 3, pr: Can't start");
    fireEvent.focus(segments[2]);
    expect(await screen.findByTestId("tasks-progress-card")).toHaveTextContent(
      "Can't start · fix failed",
    );
  });

  it("offers a task's ⋯ menu on its segment's card, and keeps the card up while it's open", async () => {
    showJournal([
      journalPlan(0, ["build"], ["deploy", ["build"]]),
      status(1, "build", "done"),
      status(2, "deploy", "failed", "The tests failed"),
    ]);
    const taskAction = vi.fn();
    const withdraw = registerTaskAction("conv", taskAction);
    try {
      renderPanel();
      const [built, failed] = screen.getAllByTestId("tasks-progress-segment");
      // A done task has nothing to offer.
      fireEvent.focus(built!);
      expect(await screen.findByTestId("tasks-progress-card")).toHaveTextContent("build");
      expect(screen.queryByTestId("tasks-progress-menu")).toBeNull();
      fireEvent.blur(built!);
      fireEvent.focus(failed!);
      await waitFor(() =>
        expect(screen.getByTestId("tasks-progress-card")).toHaveTextContent("The tests failed"),
      );
      fireEvent.pointerDown(screen.getByTestId("tasks-progress-menu"), { button: 0 });
      fireEvent.pointerUp(document);
      // Leaving the segment would close the card, but not while its menu is open.
      fireEvent.blur(failed!);
      await new Promise((resolve) => {
        setTimeout(resolve, 200);
      });
      expect(screen.getByTestId("tasks-progress-card")).toBeInTheDocument();
      expect(screen.getByTestId("tasks-progress-retry")).toHaveTextContent("Retry");
      fireEvent.click(screen.getByTestId("tasks-progress-retry"));
      expect(taskAction).toHaveBeenLastCalledWith("retry", "deploy");
      // Picking the action puts the card away.
      await waitFor(() => expect(screen.queryByTestId("tasks-progress-card")).toBeNull());
    } finally {
      act(withdraw);
    }
  });

  it("jumps to a task when its progress segment is clicked", () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      showJournal([journalPlan(0, ["a"], ["b"], ["c"])]);
      renderPanel();
      fireEvent.click(screen.getAllByTestId("tasks-progress-segment")[2]);
      const row = screen.getAllByTestId("tasks-row")[2];
      expect(scrollIntoView.mock.contexts[0]).toBe(row);
      expect(row.dataset.flash).toBe("true");
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it.each(["/c/conv", "/grid"])(
    "takes a started task from %s to its newest chat marker; one not started doesn't link",
    (initialEntry) => {
      const onShowInChat = vi.fn();
      showJournal([
        journalPlan(0, ["deploy"], ["verify", ["deploy"]], ["video", ["verify"]]),
        status(1, "deploy", "started"),
        status(2, "deploy", "done", "Pod 1/1"),
        status(3, "verify", "started"),
      ]);
      renderPanel(undefined, onShowInChat, initialEntry);
      const [deploy, verify, video] = screen.getAllByTestId("tasks-row");
      // A finished task goes to where it ended, a running one to its newest start.
      for (const [row, marker] of [
        [deploy, "journal-e2"],
        [verify, "journal-e3"],
      ] as const) {
        fireEvent.click(within(row).getByTestId("tasks-row-show-in-chat"));
        const search = new URLSearchParams(screen.getByTestId("search").textContent ?? "");
        expect(search.get("message")).toBe(marker);
        expect(search.get("message_request")).toBeTruthy();
        expect(screen.getByTestId("search")).toHaveAttribute("data-pathname", "/c/conv");
      }
      expect(onShowInChat).toHaveBeenCalledTimes(2);
      expect(within(video).queryByTestId("tasks-row-show-in-chat")).toBeNull();
      // Its history opens from the chevron instead.
      expect(within(video).getByTestId("tasks-row-history")).toBeTruthy();
    },
  );

  it("reveals a completed task before applying a chat marker focus", async () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    try {
      const steps = Array.from({ length: 9 }, (_, i): [string] => [`row-${i}`]);
      showJournal([journalPlan(0, ...steps), status(1, "row-2", "done")]);
      renderPanel();
      expect(screen.getAllByTestId("tasks-row")).toHaveLength(8);
      act(() => openTasksTab("conv", "row-2"));
      await waitFor(() => {
        const rows = screen.getAllByTestId("tasks-row");
        expect(rows).toHaveLength(9);
        expect(rows.at(-1)).toHaveAttribute("data-step-id", "row-2");
        expect(rows.at(-1)).toHaveAttribute("data-flash", "true");
      });
      expect(scroll.mock.contexts[0]).toHaveAttribute("data-step-id", "row-2");
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("scrolls to and highlights the task a chat marker asks for", async () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      showJournal([journalPlan(0, ["a"], ["b"], ["c"])]);
      renderPanel();
      act(() => openTasksTab("conv", "c"));
      const row = screen.getAllByTestId("tasks-row")[2];
      await waitFor(() => expect(row.dataset.flash).toBe("true"));
      expect(scrollIntoView.mock.contexts[0]).toBe(row);
      expect(useSessionTasksActions.getState().taskToShow).toBeNull();
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("leaves a marker's request for the panel that replaces one unmounted before it showed", async () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      showJournal([journalPlan(0, ["a"], ["b"], ["c"])]);
      renderPanel();
      act(() => openTasksTab("conv", "c"));
      // The rail remounts its tab before the next frame, as opening it can.
      cleanup();
      renderPanel();
      const row = screen.getAllByTestId("tasks-row")[2];
      await waitFor(() => expect(row.dataset.flash).toBe("true"));
      expect(useSessionTasksActions.getState().taskToShow).toBeNull();
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("offers Save as workflow in the plan's menu once the composer can save", async () => {
    const named = journalPlan(0, ["baseline"]);
    named.content.name = "Cut GET /orders p95 by 20%";
    showJournal([named]);
    renderPanel();
    expect(screen.queryByTestId("tasks-plan-menu")).toBeNull();
    cleanup();

    const save = vi.fn();
    const withdraw = registerSaveWorkflow("conv", save);
    try {
      renderPanel();
      fireEvent.pointerDown(screen.getByTestId("tasks-plan-menu"), { button: 0 });
      fireEvent.click(screen.getByTestId("tasks-save-workflow"));
      await waitFor(() => expect(save).toHaveBeenCalledWith("Cut GET /orders p95 by 20%"));
    } finally {
      act(withdraw);
    }
  });

  it.each([false, true])(
    "disables saving an existing workflow and explains where to edit it (replanned: %s)",
    async (replanned) => {
      const workflowId = "0123456789abcdef0123456789abcdef";
      showJournal([
        { ...journalPlan(0, ["explore"]), workflow_id: workflowId },
        ...(replanned ? [journalPlan(1, ["explore"], ["fix", ["explore"]])] : []),
      ]);
      const save = vi.fn();
      const withdraw = registerSaveWorkflow("conv", save);
      const user = userEvent.setup();
      try {
        renderPanel();
        await user.click(screen.getByRole("button", { name: "Plan actions" }));
        const item = screen.getByRole("menuitem", { name: "Save as workflow…" });
        expect(item).toHaveAttribute("aria-disabled", "true");
        expect(item).toHaveAccessibleDescription(
          "Already saved as a workflow. Open the workflow to edit it.",
        );
        await user.hover(item);
        expect(await screen.findByRole("tooltip")).toHaveTextContent(
          "Already saved as a workflow. Open the workflow to edit it.",
        );

        await user.click(item);
        await user.keyboard("{Enter} ");
        expect(screen.getByRole("menu")).toBeInTheDocument();
        await user.keyboard("{Escape}");
        await act(
          () =>
            new Promise<void>((resolve) => {
              requestAnimationFrame(() => resolve());
            }),
        );
        expect(save).not.toHaveBeenCalled();
      } finally {
        act(withdraw);
      }
    },
  );

  it("offers Run on a ready task, Continue on a stopped one or one waiting for you, and Retry on a failed one", () => {
    showJournal([
      journalPlan(0, ["baseline"], ["ship"], ["docs", ["ship"]], ["approve"], ["deploy"]),
      status(1, "baseline", "started"),
      status(2, "approve", "needs_input", "Deploy to prod now?"),
      status(3, "deploy", "failed", "The tests failed"),
    ]);
    renderPanel();
    expect(screen.queryByTestId("tasks-row-menu")).toBeNull();
    cleanup();

    const taskAction = vi.fn();
    const withdraw = registerTaskAction("conv", taskAction);
    try {
      renderPanel();
      const [stopped, ready, waiting, needsYou, failed] = screen.getAllByTestId("tasks-row");
      fireEvent.pointerDown(within(stopped!).getByTestId("tasks-row-menu"), { button: 0 });
      fireEvent.click(screen.getByTestId("tasks-row-continue"));
      expect(taskAction).toHaveBeenLastCalledWith("continue", "baseline");
      fireEvent.pointerDown(within(ready!).getByTestId("tasks-row-menu"), { button: 0 });
      fireEvent.click(screen.getByTestId("tasks-row-run"));
      expect(taskAction).toHaveBeenLastCalledWith("run", "ship");
      // A task still waiting on another has nothing to offer.
      expect(within(waiting!).queryByTestId("tasks-row-menu")).toBeNull();
      // Continue on a task waiting for you lets the agent go ahead with it.
      fireEvent.pointerDown(within(needsYou!).getByTestId("tasks-row-menu"), { button: 0 });
      expect(screen.getByTestId("tasks-row-proceed")).toHaveTextContent("Continue");
      fireEvent.click(screen.getByTestId("tasks-row-proceed"));
      expect(taskAction).toHaveBeenLastCalledWith("proceed", "approve");
      fireEvent.pointerDown(within(failed!).getByTestId("tasks-row-menu"), { button: 0 });
      expect(screen.getByTestId("tasks-row-retry")).toHaveTextContent("Retry");
      fireEvent.click(screen.getByTestId("tasks-row-retry"));
      expect(taskAction).toHaveBeenLastCalledWith("retry", "deploy");

      // Once the agent works on the started task again, it has nothing to continue.
      setSession({ sessionStatus: "running" });
      const [running] = screen.getAllByTestId("tasks-row");
      expect(within(running!).queryByTestId("tasks-row-menu")).toBeNull();
    } finally {
      act(withdraw);
    }
  });

  it("takes Continue to the question a waiting task's agent waits on, rather than messaging it", () => {
    showJournal([
      journalPlan(0, ["approve"], ["docs"]),
      status(1, "approve", "needs_input", "Deploy to prod now?"),
      status(2, "docs", "needs_input", "Paused at your request"),
    ]);
    const question = {
      type: "elicitation",
      elicitationId: "elicit_approve",
      status: "pending",
      phase: "workflow_request_input",
      journalStep: "approve",
    };
    setSession({ blocks: [question] as unknown as ConversationState["blocks"] });
    const taskAction = vi.fn();
    const onShowInChat = vi.fn();
    const withdraw = registerTaskAction("conv", taskAction);
    try {
      renderPanel(undefined, onShowInChat);
      const [approve, docs] = screen.getAllByTestId("tasks-row");
      fireEvent.pointerDown(within(approve!).getByTestId("tasks-row-menu"), { button: 0 });
      fireEvent.click(screen.getByTestId("tasks-row-proceed"));
      expect(taskAction).not.toHaveBeenCalled();
      expect(onShowInChat).toHaveBeenCalledOnce();
      const search = new URLSearchParams(screen.getByTestId("search").textContent ?? "");
      expect(search.get("message")).toBe("elicit_approve");

      // A task with no question waiting still asks the agent to go ahead.
      fireEvent.pointerDown(within(docs!).getByTestId("tasks-row-menu"), { button: 0 });
      fireEvent.click(screen.getByTestId("tasks-row-proceed"));
      expect(taskAction).toHaveBeenCalledWith("proceed", "docs");
    } finally {
      act(withdraw);
    }
  });

  it("offers Stop on a running task while the composer can stop the agent", () => {
    showJournal([journalPlan(0, ["baseline"]), status(1, "baseline", "started")]);
    setSession({ sessionStatus: "running" });
    renderPanel();
    expect(screen.queryByTestId("tasks-row-menu")).toBeNull();
    cleanup();

    const stop = vi.fn();
    const withdraw = registerStopWork("conv", stop);
    try {
      renderPanel();
      fireEvent.pointerDown(screen.getByTestId("tasks-row-menu"), { button: 0 });
      fireEvent.click(screen.getByTestId("tasks-row-stop"));
      expect(stop).toHaveBeenCalledTimes(1);
    } finally {
      act(withdraw);
    }
  });

  it("offers play in the header once the agent stopped with tasks left, and stop while it works", () => {
    const named = journalPlan(0, ["baseline"], ["ship", ["baseline"]]);
    named.content.name = "Ship the fix";
    showJournal([named, status(1, "baseline", "started")]);
    setSession({ sessionStatus: "idle" });
    // Without the composer's action, a viewer gets no play button.
    renderPanel();
    expect(screen.queryByTestId("plan-continue")).toBeNull();
    cleanup();

    const continuePlan = vi.fn();
    const stop = vi.fn();
    const withdrawContinue = registerContinuePlan("conv", continuePlan);
    try {
      renderPanel();
      fireEvent.click(screen.getByTestId("plan-continue"));
      expect(continuePlan).toHaveBeenCalledWith("Ship the fix");
      expect(screen.queryByTestId("plan-stop")).toBeNull();
      cleanup();

      setSession({ sessionStatus: "running" });
      const withdrawStop = registerStopWork("conv", stop);
      try {
        renderPanel();
        expect(screen.queryByTestId("plan-continue")).toBeNull();
        fireEvent.click(screen.getByTestId("plan-stop"));
        expect(stop).toHaveBeenCalledTimes(1);
      } finally {
        act(withdrawStop);
      }
    } finally {
      act(withdrawContinue);
    }
  });

  describe("after Stop", () => {
    const named = journalPlan(0, ["baseline"], ["ship", ["baseline"]]);
    named.content.name = "Ship the fix";

    /** Registers the composer's Stop, whose message the session takes once `deliver` settles. */
    function registerTrackedStop() {
      let deliver!: (receipt: MessageReceipt | null) => void;
      const withdraw = registerStopWork(
        "conv",
        () =>
          void trackPlanStop(
            "conv",
            () =>
              new Promise<MessageReceipt | null>((resolve) => {
                deliver = resolve;
              }),
          ),
      );
      onTestFinished(() => act(withdraw));
      onTestFinished(() => usePlanStops.setState({ requests: {}, settledStops: {} }));
      return (taken: boolean) => act(async () => deliver(taken ? {} : null));
    }

    beforeEach(() => {
      showJournal([named, status(1, "baseline", "started")]);
      const withdrawContinue = registerContinuePlan("conv", vi.fn());
      onTestFinished(() => act(withdrawContinue));
    });

    it("shows Stopping… until the agent and its background work stop, then Continue", async () => {
      const deliver = registerTrackedStop();
      setSession({ sessionStatus: "running" });
      renderPanel();
      expect(screen.getByTestId("tasks-row-menu")).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("plan-stop"));

      expect(screen.getByTestId("plan-stopping")).toBeDisabled();
      expect(screen.getByTestId("plan-stopping")).toHaveTextContent("Stopping…");
      expect(screen.queryByTestId("plan-stop")).toBeNull();
      // Its running task doesn't offer Stop again.
      expect(screen.queryByTestId("tasks-row-menu")).toBeNull();
      await deliver(true);
      expect(screen.getByTestId("plan-stopping")).toBeInTheDocument();

      // The agent's turn ends while its background work still runs.
      setSession({ sessionStatus: "idle", backgroundTaskCount: 1 });
      expect(screen.getByTestId("plan-stopping")).toBeInTheDocument();
      setSession({ backgroundTaskCount: 0 });
      expect(screen.queryByTestId("plan-stopping")).toBeNull();
      expect(screen.getByTestId("plan-continue")).toBeInTheDocument();
      expect(screen.getByTestId("tasks-paused")).toHaveTextContent("Paused");
    });

    it("restores Stop when the session doesn't take the stop message", async () => {
      const deliver = registerTrackedStop();
      setSession({ sessionStatus: "running" });
      renderPanel();
      fireEvent.click(screen.getByTestId("plan-stop"));
      expect(screen.getByTestId("plan-stopping")).toBeInTheDocument();

      await deliver(false);
      expect(screen.queryByTestId("plan-stopping")).toBeNull();
      expect(screen.getByTestId("plan-stop")).toBeEnabled();
    });
  });

  it("hides run controls after the final step finishes, even with unfinished earlier steps", () => {
    showJournal([
      journalPlan(0, ["explore"], ["work", ["explore"]], ["report", ["work"]]),
      status(1, "explore", "done"),
      status(2, "report", "done"),
    ]);
    const withdrawContinue = registerContinuePlan("conv", vi.fn());
    const withdrawStop = registerStopWork("conv", vi.fn());
    try {
      setSession({ sessionStatus: "running" });
      renderPanel();
      expect(screen.queryByTestId("plan-stop")).toBeNull();
      expect(screen.queryByTestId("plan-continue")).toBeNull();

      setSession({ sessionStatus: "idle" });
      expect(screen.queryByTestId("plan-stop")).toBeNull();
      expect(screen.queryByTestId("plan-continue")).toBeNull();
      expect(screen.queryByTestId("tasks-paused")).toBeNull();

      showJournal([
        journalPlan(0, ["explore"], ["work", ["explore"]], ["report", ["work"]]),
        status(1, "explore", "done"),
        status(2, "report", "done"),
        status(3, "work", "started"),
      ]);
      setSession({ sessionStatus: "running" });
      expect(screen.getByTestId("plan-stop")).toBeInTheDocument();
      setSession({ sessionStatus: "idle" });
      expect(screen.getByTestId("plan-continue")).toBeInTheDocument();

      showJournal([
        journalPlan(0, ["explore"], ["work", ["explore"]], ["report", ["work"]]),
        status(1, "explore", "done"),
        status(2, "report", "done"),
        journalPlan(3, ["explore"], ["review", ["explore"]], ["report", ["review"]]),
      ]);
      setSession({ sessionStatus: "running" });
      expect(screen.getByTestId("plan-stop")).toBeInTheDocument();
      setSession({ sessionStatus: "idle" });
      expect(screen.getByTestId("plan-continue")).toBeInTheDocument();

      const dependencyEntries = [
        journalPlan(0, ["review"], ["report"]),
        status(1, "review", "started"),
        status(2, "report", "done"),
        journalPlan(3, ["review"], ["report", ["review"]]),
      ];
      showJournal(dependencyEntries);
      setSession({ sessionStatus: "running" });
      expect(screen.getByTestId("plan-stop")).toBeInTheDocument();
      setSession({ sessionStatus: "idle" });
      expect(screen.getByTestId("plan-continue")).toBeInTheDocument();
      showJournal([...dependencyEntries, status(4, "review", "done"), status(5, "report", "done")]);
      setSession({ sessionStatus: "running" });
      expect(screen.queryByTestId("plan-stop")).toBeNull();
      setSession({ sessionStatus: "idle" });
      expect(screen.queryByTestId("plan-continue")).toBeNull();
    } finally {
      act(withdrawContinue);
      act(withdrawStop);
    }
  });

  it("heads the list with the plan's name", () => {
    const named = journalPlan(0, ["baseline"]);
    named.content.name = "Cut GET /orders p95 by 20%";
    showJournal([named]);
    renderPanel();
    expect(screen.getByTestId("tasks-plan-name").textContent).toBe("Cut GET /orders p95 by 20%");
    // The name is the heading, level with "Updated …"; the tab already says Tasks.
    expect(screen.getByRole("heading", { name: "Cut GET /orders p95 by 20%" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Tasks" })).toBeNull();
  });

  it("opens the plan on its graph, with where each task stands and its ⋯ action", async () => {
    const entries = [
      journalPlan(0, ["baseline"], ["batch", ["baseline"]], ["pool", ["baseline"]]),
      status(1, "baseline", "done"),
      status(2, "batch", "failed", "Reverted"),
      status(3, "pool", "needs_input", "Raise the pool size?"),
    ];
    showJournal(entries);
    const question = {
      type: "elicitation",
      elicitationId: "elicit_pool",
      status: "pending",
      phase: "workflow_request_input",
      journalStep: "pool",
    };
    setSession({ blocks: [question] as unknown as ConversationState["blocks"] });
    const taskAction = vi.fn();
    const withdraw = registerTaskAction("conv", taskAction);
    try {
      const { rerender } = renderPanel();
      const showSession = (conversationId: string) =>
        rerender(
          <>
            <TasksPanel conversationId={conversationId} active />
            <SearchProbe />
          </>,
        );
      // The fullscreen glyph a run row's graph button shows too.
      const { container: fullscreenGlyph } = render(<FullscreenIcon />);
      expect(screen.getByTestId("tasks-plan-graph").innerHTML).toBe(fullscreenGlyph.innerHTML);
      fireEvent.click(screen.getByTestId("tasks-plan-graph"));
      const overlay = await screen.findByTestId("workflow-graph-overlay");
      expect(overlay).toHaveAttribute("data-title", "The plan");
      expect(overlay).toHaveAttribute("data-steps", "baseline< batch<baseline pool<baseline");
      expect(overlay).toHaveTextContent("baseline:done batch:failed pool:needs_input");
      fireEvent.click(within(overlay).getByRole("button", { name: "retry batch" }));
      expect(taskAction).toHaveBeenCalledWith("retry", "batch");
      // The open graph follows the journal: once batch starts again, it offers Continue.
      showJournal([...entries, status(4, "batch", "started")]);
      showSession("conv");
      expect(overlay).toHaveTextContent("baseline:done batch:stopped pool:needs_input");
      expect(within(overlay).getByRole("button", { name: "continue batch" })).toBeTruthy();
      // Continue shows the task's question in the chat, which the graph would cover.
      fireEvent.click(within(overlay).getByRole("button", { name: "proceed pool" }));
      expect(screen.queryByTestId("workflow-graph-overlay")).toBeNull();
      const search = new URLSearchParams(screen.getByTestId("search").textContent ?? "");
      expect(search.get("message")).toBe("elicit_pool");

      fireEvent.click(screen.getByTestId("tasks-plan-graph"));
      fireEvent.click(
        within(await screen.findByTestId("workflow-graph-overlay")).getByRole("button", {
          name: "Close graph",
        }),
      );
      expect(screen.queryByTestId("workflow-graph-overlay")).toBeNull();

      // Leaving the session closes the graph, and coming back doesn't reopen it.
      fireEvent.click(screen.getByTestId("tasks-plan-graph"));
      await screen.findByTestId("workflow-graph-overlay");
      showSession("other");
      expect(screen.queryByTestId("workflow-graph-overlay")).toBeNull();
      showSession("conv");
      expect(screen.getByTestId("tasks-plan-graph")).toBeTruthy();
      expect(screen.queryByTestId("workflow-graph-overlay")).toBeNull();
    } finally {
      act(withdraw);
    }
    cleanup();

    // Statuses written without a plan say nothing about what waits on what.
    showJournal([status(1, "baseline", "done")]);
    renderPanel();
    expect(screen.getByTestId("tasks-row")).toBeTruthy();
    expect(screen.queryByTestId("tasks-plan-graph")).toBeNull();
  });

  it("counts completed and failed separately when the last task failed", () => {
    showJournal([journalPlan(0, ["a"], ["b"]), status(1, "a", "done"), status(2, "b", "failed")]);
    renderPanel();
    expect(screen.getByTestId("tasks-summary").textContent).toBe("1 / 2 completed");
    expect(screen.getByText("1 failed")).toBeTruthy();
  });

  it("shows a started task as running only while the session works", () => {
    showJournal([journalPlan(0, ["baseline"]), status(1, "baseline", "started")]);
    renderPanel();
    const step = () => screen.getByTestId("tasks-row");
    expect(step().dataset.state).toBe("stopped");
    expect(step().textContent).toMatch(/Started .+ ago, nobody working/);
    expect(within(step()).getByRole("img", { name: "Paused" })).toHaveAttribute("title", "Paused");

    setSession({ sessionStatus: "running" });
    expect(step().dataset.state).toBe("running");
    expect(within(step()).getByRole("img", { name: "In progress" })).toHaveAttribute(
      "title",
      "In progress",
    );
  });

  it("counts a running task's time up every second", () => {
    vi.useFakeTimers();
    try {
      const start = status(1, "build", "started");
      vi.setSystemTime((start.created_at + 10) * 1000);
      showJournal([journalPlan(0, ["build"]), start]);
      setSession({ sessionStatus: "running" });
      renderPanel();
      const elapsed = () => within(screen.getByTestId("tasks-row")).getByTitle(/^Started/);
      expect(elapsed().textContent).toBe("10s");
      act(() => vi.advanceTimersByTime(1000));
      expect(elapsed().textContent).toBe("11s");
      act(() => vi.advanceTimersByTime(1000));
      expect(elapsed().textContent).toBe("12s");
    } finally {
      vi.useRealTimers();
    }
  });

  describe("a task whose start the agent restates with each push", () => {
    // The newest start is 32m 6s old; the first, 4h 7m.
    const at = (seconds: number) => 1_762_534_860 + seconds;
    const now = at(14_840);
    const starts = [0, 4_534, 4_982, 6_440, 7_924, 11_124, 12_914].map((seconds, index) =>
      journalEntry(index + 1, {
        kind: "status",
        step: "ci",
        created_at: at(seconds),
        content: { status: "started", text: `Pushed fix ${index + 1}` },
      }),
    );
    beforeEach(() => {
      vi.useFakeTimers();
      vi.setSystemTime(now * 1000);
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it("counts its time from the first start while it runs", () => {
      showJournal([journalPlan(0, ["ci"]), ...starts]);
      setSession({ sessionStatus: "running" });
      renderPanel();
      const elapsed = within(screen.getByTestId("tasks-row")).getByTitle(/^Started/);
      expect([elapsed.textContent, elapsed.title]).toEqual([
        "4h 7m",
        `Started ${absoluteTime(at(0) * 1000)}`,
      ]);
    });

    it("says it started at the first start once it stops", () => {
      showJournal([journalPlan(0, ["ci"]), ...starts]);
      renderPanel();
      const row = screen.getByTestId("tasks-row");
      expect(row).toHaveAttribute("data-state", "stopped");
      expect(row).toHaveTextContent("Started 4h ago · Pushed fix 7");
    });

    it("spans its finished time from the first start", () => {
      const done = journalEntry(starts.length + 1, {
        kind: "status",
        step: "ci",
        created_at: now,
        content: { status: "done", text: "CI is green" },
      });
      showJournal([journalPlan(0, ["ci"]), ...starts, done]);
      renderPanel();
      const clock = (seconds: number) =>
        new Date(seconds * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      const ended = within(screen.getByTestId("tasks-row")).getByText(
        formatMessageTimestamp(done.created_at),
      );
      expect(ended).toHaveAttribute("title", `${clock(at(0))} – ${clock(now)}`);
    });
  });

  it("keeps Stop available while background work runs after the main turn ends", () => {
    showJournal([journalPlan(0, ["deploy"]), status(1, "deploy", "started")]);
    const stop = vi.fn();
    const withdraw = registerStopWork("conv", stop);
    try {
      renderPanel();
      const step = () => screen.getByTestId("tasks-row");
      expect(step().dataset.state).toBe("stopped");
      expect(screen.queryByTestId("plan-stop")).toBeNull();
      // The agent's turn ended, but the deploy it left running is still going.
      setSession({ backgroundTaskCount: 1 });
      expect(step().dataset.state).toBe("running");
      fireEvent.click(screen.getByTestId("plan-stop"));
      expect(stop).toHaveBeenCalledOnce();
      setSession({ backgroundTaskCount: 0 });
      expect(step().dataset.state).toBe("stopped");
      expect(screen.queryByTestId("plan-stop")).toBeNull();
    } finally {
      act(withdraw);
    }
  });

  it.each([
    { source: "background work", activity: { background_work_running: true } },
    { source: "child activity", activity: { status: "running" as const } },
  ])("keeps tasks running with an idle parent and sidebar $source", ({ activity }) => {
    showJournal([journalPlan(0, ["deploy"]), status(1, "deploy", "started")]);
    vi.mocked(useOptionalLoadedConversations).mockReturnValue({
      ...conversationPage([conversation("conv", activity)]).data!,
      pageParams: [undefined],
    });
    setSession({ sessionStatus: "running" });
    const { rerender } = renderPanel();

    // An active goal can outlive its turn with no background terminals counted.
    setSession({ sessionStatus: "idle", backgroundTaskCount: 0 });
    expect(screen.getByTestId("tasks-row")).toHaveAttribute("data-state", "running");
    expect(screen.queryByTestId("tasks-paused")).toBeNull();

    // Native task lists use the same activity as journal plans.
    showJournal([]);
    setSession({
      todos: [{ content: "Deploy", status: "in_progress", activeForm: "Deploying" }],
    });
    expect(screen.getByTestId("tasks-row")).toHaveAttribute("data-state", "running");

    let withdrawStop = () => {};
    act(() => {
      withdrawStop = registerStopWork("conv", vi.fn());
    });
    try {
      showJournal([status(1, "deploy", "done")]);
      setSession({
        todos: [{ content: "Deploy", status: "completed", activeForm: "Deploying" }],
      });
      // A status without its plan cannot declare the workflow complete.
      expect(screen.getByTestId("plan-stop")).toBeInTheDocument();
    } finally {
      act(withdrawStop);
    }
    showJournal([]);
    setSession({
      todos: [{ content: "Deploy", status: "in_progress", activeForm: "Deploying" }],
    });

    vi.mocked(useOptionalLoadedConversations).mockReturnValue({
      ...conversationPage([conversation("conv")]).data!,
      pageParams: [undefined],
    });
    rerender(<TasksPanel conversationId="conv" active />);
    expect(screen.getByTestId("tasks-row")).toHaveAttribute("data-state", "stopped");
  });

  it("shows a task waiting for you in pink, and counts it in the summary", () => {
    showJournal([
      journalPlan(0, ["build"], ["approve", ["build"]], ["ship", ["approve"]]),
      status(1, "build", "done", "Image built"),
      status(2, "approve", "needs_input", "Approve the deploy to prod?"),
    ]);
    setSession({ sessionStatus: "running" });
    renderPanel();
    const [, approve, ship] = screen.getAllByTestId("tasks-row");
    expect(approve.dataset.state).toBe("needs_input");
    expect(approve.textContent).toContain("Waiting for you · Approve the deploy to prod?");
    expect(within(approve).getByRole("img", { name: "Waiting for you" })).toBeTruthy();
    expect(within(approve).getByText("Waiting for you")).toHaveClass("text-brand-accent");
    expect(ship.dataset.state).toBe("waiting");
    expect(screen.getByText("1 waiting for you")).toHaveClass("text-brand-accent");
  });

  it.each([
    ["own blocking", {}, true],
    ["own explicit target", { targetSessionId: "conv" }, true],
    ["nonblocking", { isBlocking: false }, false],
    ["mirrored child", { targetSessionId: "child" }, false],
  ] as const)("only pauses for own blocking chat prompts: %s", (_label, fields, waiting) => {
    showJournal([journalPlan(0, ["tests"]), status(1, "tests", "started")]);
    setSession({ sessionStatus: "running" });
    const withdrawStop = registerStopWork("conv", vi.fn());
    const withdrawAction = registerTaskAction("conv", vi.fn());
    try {
      renderPanel();
      const row = () => screen.getByTestId("tasks-row");
      expect(row().dataset.state).toBe("running");
      const prompt = { type: "elicitation", elicitationId: "e1", status: "pending", ...fields };
      setSession({ blocks: [prompt] as unknown as ConversationState["blocks"] });
      expect(row().dataset.state).toBe(waiting ? "needs_input" : "running");
      expect(row().textContent?.includes("Waiting for you · Respond in the chat")).toBe(waiting);
      fireEvent.pointerDown(within(row()).getByTestId("tasks-row-menu"), { button: 0 });
      const action = screen.getByTestId(waiting ? "tasks-row-proceed" : "tasks-row-stop");
      expect(action).toHaveTextContent(waiting ? "Continue" : "Stop");
      fireEvent.click(action);
      setSession({
        blocks: [{ ...prompt, status: "responded" }] as unknown as ConversationState["blocks"],
      });
      expect(row().dataset.state).toBe("running");
    } finally {
      act(withdrawStop);
      act(withdrawAction);
    }
  });

  it("leaves the other running tasks running while a workflow question waits", () => {
    showJournal([
      journalPlan(0, ["tests"], ["docs"]),
      status(1, "tests", "started"),
      status(2, "docs", "needs_input", "Which docs site?"),
    ]);
    const question = {
      type: "elicitation",
      elicitationId: "e1",
      status: "pending",
      phase: "workflow_request_input",
    };
    setSession({
      sessionStatus: "running",
      blocks: [question] as unknown as ConversationState["blocks"],
    });
    renderPanel();
    const [tests, docs] = screen.getAllByTestId("tasks-row");
    expect(tests.dataset.state).toBe("running");
    expect(docs.dataset.state).toBe("needs_input");
    expect(screen.getByText("1 waiting for you")).toBeTruthy();
  });

  it("says an idle list paused while a task could run, or that an automation's run ended", () => {
    showJournal([journalPlan(0, ["a"], ["b", ["a"]]), status(1, "a", "done", "ok")]);
    const { unmount } = renderPanel();
    expect(screen.getByTestId("tasks-paused").textContent).toBe("· Paused");
    setSession({ sessionStatus: "running" });
    expect(screen.queryByTestId("tasks-paused")).toBeNull();
    unmount();
    setSession({ sessionStatus: "idle" });
    showJournal([journalPlan(0, ["a"], ["b", ["a"]]), status(1, "a", "done", "ok", RUN)]);
    renderPanel();
    expect(screen.getByTestId("tasks-paused").textContent).toBe("· Run ended");
  });

  it("counts a busy sub-agent as work, but not a side chat", () => {
    showJournal([journalPlan(0, ["deploy"]), status(1, "deploy", "started")]);
    vi.mocked(useOptionalLoadedConversations).mockReturnValue({
      ...conversationPage([conversation("conv", { status: "idle" })]).data!,
      pageParams: [undefined],
    });
    const busy = (labels: Record<string, string>) =>
      vi.mocked(useChildSessions).mockReturnValue({
        children: [{ id: "child", busy: true, labels }] as ChildSessionInfo[],
      } as never);
    const stop = vi.fn();
    const withdraw = registerStopWork("conv", stop);
    try {
      busy({ "omnigent.side_chat": "1", "omnigent.fork.source_id": "conv" });
      const { unmount } = renderPanel();
      expect(screen.getByTestId("tasks-row").dataset.state).toBe("stopped");
      expect(screen.queryByTestId("plan-stop")).toBeNull();
      unmount();
      busy({});
      renderPanel();
      expect(screen.getByTestId("tasks-row").dataset.state).toBe("running");
      fireEvent.click(screen.getByTestId("plan-stop"));
      expect(stop).toHaveBeenCalledOnce();
    } finally {
      act(withdraw);
    }
  });

  it("marks where a task restarted in its history", () => {
    showJournal([
      journalPlan(0, ["deploy"]),
      status(1, "deploy", "started"),
      status(2, "deploy", "failed", "Stopped during the build"),
      status(3, "deploy", "started", "Redeploying"),
    ]);
    renderPanel();
    fireEvent.click(within(screen.getByTestId("tasks-row")).getByTestId("tasks-row-history"));
    const history = screen.getByRole("list", { name: "deploy history" });
    expect(
      within(history)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual([
      expect.stringMatching(/^Started/),
      expect.stringMatching(/^Failed · Stopped during the build/),
      "Restarted",
      expect.stringMatching(/^Started · Redeploying/),
    ]);
  });

  it("opens a task's history: what it waits on, then its entries, oldest first", () => {
    showJournal([
      journalPlan(0, ["profile"], ["batch"], ["pool", ["profile", "batch"]]),
      status(1, "pool", "started"),
      status(2, "pool", "failed", "Reverted"),
    ]);
    renderPanel();
    const pool = screen.getAllByTestId("tasks-row")[2];
    fireEvent.click(within(pool).getByTestId("tasks-row-history"));
    expect(within(pool).getByText(/^After/).textContent).toBe("After profile and batch");
    const history = screen.getByRole("list", { name: "pool history" });
    expect(
      within(history)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual([expect.stringMatching(/^Started/), expect.stringMatching(/^Failed · Reverted/)]);
  });

  it("previews a task's goal as plain text, and shows all of it as Markdown in its history", async () => {
    const goal = [
      "**Inputs:** the flaky test's name.",
      "",
      "**What it does:**",
      "- Reruns it",
      "- Fixes its cause",
      "",
      "**Outputs:** a passing run.",
      "",
      // Details past the preview's cutoff, which only the history shows.
      `**Details:** ${"Check the logs. ".repeat(130)}Then run the sentinel-check command.`,
    ].join("\n");
    const preview =
      "Inputs: the flaky test's name. What it does: Reruns it · Fixes its cause · Outputs: a passing run.";
    showJournal([
      journalEntry(0, {
        kind: "plan",
        content: {
          name: "The plan",
          version: 1,
          source: "agent",
          steps: [
            { id: "rerun", name: "Rerun the test", goal, depends_on: [] },
            { id: "fix", name: "Fix the test", goal, depends_on: ["rerun"] },
          ],
        },
      }),
    ]);
    renderPanel();
    const [ready, waiting] = screen.getAllByTestId("tasks-row");
    // Rows show the state reason; the goal preview lives in the hover card and full Markdown in history.
    expect(ready).toHaveTextContent("Ready to start");
    expect(waiting).toHaveTextContent("Waiting for Rerun the test to finish");
    fireEvent.focus(screen.getAllByTestId("tasks-progress-segment")[1]);
    const card = await screen.findByTestId("tasks-progress-card");
    expect(card).toHaveTextContent(preview);
    for (const element of [ready, waiting, card]) {
      expect(element.textContent).not.toContain("**");
      expect(element.textContent).not.toContain("sentinel-check");
    }

    // The row shows only the start of the goal, so its history shows all of it.
    fireEvent.click(within(waiting).getByTestId("tasks-row-history"));
    expect(within(waiting).getByText("Inputs:")).toHaveAttribute("data-streamdown", "strong");
    expect(
      within(waiting)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual(["Reruns it", "Fixes its cause"]);
    expect(within(waiting).getByText(/Then run the sentinel-check command\.$/)).toBeInTheDocument();
  });

  it("leaves a goal with no text out of a task's card, rather than an empty line", async () => {
    showJournal([
      journalEntry(0, {
        kind: "plan",
        content: {
          name: "The plan",
          version: 1,
          source: "agent",
          steps: [{ id: "rerun", name: "Rerun the test", goal: "---", depends_on: [] }],
        },
      }),
    ]);
    renderPanel();
    fireEvent.focus(screen.getByTestId("tasks-progress-segment"));
    const card = await screen.findByTestId("tasks-progress-card");
    expect(card).toHaveTextContent("Ready to start");
    expect(card.querySelector(".line-clamp-3")).toBeNull();
  });

  it("shows when a finished task ended, stamped the way chat messages are", async () => {
    const done = status(2, "build", "done");
    const failed = status(4, "deploy", "failed", "Reverted");
    const doneWithoutStart = status(5, "docs", "done");
    showJournal([
      journalPlan(0, ["build"], ["deploy", ["build"]], ["docs"]),
      status(1, "build", "started"),
      done,
      status(3, "deploy", "started"),
      failed,
      doneWithoutStart,
    ]);
    renderPanel();
    // ICU may put a narrow no-break space before AM/PM; queries collapse it.
    const ended = (entry: JournalEntry) =>
      formatMessageTimestamp(entry.created_at).replace(/\s/g, " ");
    const [build, deploy, docs] = screen.getAllByTestId("tasks-row");
    // The end time replaces how long the task ran, a minute here.
    expect(within(build).getByText(ended(done)).tagName).toBe("TIME");
    expect(within(build).queryByText("1m")).toBeNull();
    expect(within(deploy).getByText(ended(failed))).toBeTruthy();
    expect(within(docs).getByText(ended(doneWithoutStart))).toBeTruthy();
    fireEvent.focus(screen.getAllByTestId("tasks-progress-segment")[0]);
    expect(await screen.findByTestId("tasks-progress-card")).toHaveTextContent(
      `Completed · ${ended(done)}`,
    );
  });

  it("leaves out the agent's notes, under a task, in its history and on their own", () => {
    showJournal([
      journalPlan(0, ["pool"]),
      status(1, "pool", "started"),
      journalEntry(2, { step: "pool", content: { body: "Cold connects are the slowest" } }),
      journalEntry(3, { content: { body: "Measure first" } }),
    ]);
    renderPanel();
    fireEvent.click(within(screen.getByTestId("tasks-row")).getByTestId("tasks-row-history"));
    const history = screen.getByRole("list", { name: "pool history" });
    expect(
      within(history)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual([expect.stringMatching(/^Started/)]);
    expect(screen.queryByText(/Cold connects|Measure first/)).toBeNull();
    expect(screen.queryByRole("region", { name: "Notes" })).toBeNull();
  });

  it("has no tasks yet when the agent wrote only notes, and no Runs section", () => {
    showJournal([
      journalEntry(0, { content: { body: "Measure first" } }),
      journalEntry(1, { scheduled_task_run_id: RUN, content: { body: "Stopped at the try cap" } }),
    ]);
    renderPanel();
    expect(screen.getByText("No tasks yet")).toBeTruthy();
    expect(screen.queryByText(/Measure first|try cap/)).toBeNull();
    expect(screen.queryByRole("region", { name: "Runs" })).toBeNull();
  });

  it("offers no older entries, and names no workers", () => {
    // Busy sub-agents show in the Agents tab; the Tasks tab lists only tasks.
    vi.mocked(useChildSessions).mockReturnValue({
      children: [{ id: "c1", busy: true, task_summary: "fix-3", title: "codex:fix-3" }],
    } as never);
    showJournal([journalPlan(0, ["a"])], { hasOlder: true });
    renderPanel();
    expect(screen.queryByText(/workers? running/)).toBeNull();
    expect(screen.queryByRole("button", { name: /older/ })).toBeNull();
  });

  it("renders semantic state icons with tooltips (no numbered circles), including blocked Can't start", () => {
    showJournal([
      journalPlan(
        0,
        ["done-step"],
        ["run-step"],
        ["ask-step"],
        ["ready-step", ["done-step"]],
        ["wait-step", ["run-step"]],
        ["fail-step"],
        ["blocked-step", ["fail-step"]],
      ),
      status(1, "done-step", "done", "Merged"),
      status(2, "run-step", "started", "Running tests"),
      status(3, "ask-step", "needs_input", "Approve deploy"),
      status(4, "fail-step", "failed", "Build broke"),
    ]);
    setSession({ sessionStatus: "running" });
    renderPanel();
    const rows = screen.getAllByTestId("tasks-row");
    const expected = [
      "Completed",
      "In progress",
      "Waiting for you",
      "Ready",
      "Not started",
      "Failed",
      "Can't start",
    ];
    rows.forEach((row, index) => {
      const glyph = within(row).getByRole("img", { name: expected[index] });
      expect(glyph).toHaveAttribute("title", expected[index]);
      expect(glyph.textContent).toBe("");
      expect(glyph.querySelector("svg")).not.toBeNull();
    });
    expect(screen.getByTestId("tasks-summary")).toHaveTextContent("1 / 7 completed");
    expect(screen.getByText("1 waiting for you")).toBeInTheDocument();
    expect(screen.getByText("1 in progress")).toBeInTheDocument();
    expect(screen.getByText("1 failed")).toBeInTheDocument();
  });

  it("opens the state legend on hover, pins on click, and closes on outside click or Escape", async () => {
    showJournal([journalPlan(0, ["build"]), status(1, "build", "started")]);
    renderPanel();
    const trigger = screen.getByTestId("tasks-legend-trigger");
    expect(screen.queryByTestId("tasks-legend-popover")).toBeNull();

    // Hover opens the legend, and leaving closes it when unpinned.
    fireEvent.pointerEnter(trigger, { pointerType: "mouse" });
    const popover = await screen.findByTestId("tasks-legend-popover");
    expect(popover).toHaveTextContent("What each icon means");
    for (const label of [
      "In progress",
      "Waiting for you",
      "Queued",
      "Ready",
      "Not started",
      "Paused",
      "Completed",
      "Failed",
      "Can't start",
    ]) {
      expect(within(popover).getByText(label)).toBeInTheDocument();
    }
    fireEvent.pointerLeave(trigger, { pointerType: "mouse" });
    await waitFor(() => expect(screen.queryByTestId("tasks-legend-popover")).toBeNull());

    // Hover + click pins the legend so pointer leave keeps it open.
    fireEvent.pointerEnter(trigger, { pointerType: "mouse" });
    await screen.findByTestId("tasks-legend-popover");
    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("data-pinned", "true");
    fireEvent.pointerLeave(trigger, { pointerType: "mouse" });
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 200);
    });
    expect(screen.getByTestId("tasks-legend-popover")).toBeInTheDocument();

    // Pressing Escape closes the pinned legend.
    fireEvent.keyDown(document.body, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("tasks-legend-popover")).toBeNull());
    expect(trigger).not.toHaveAttribute("data-pinned");

    // Re-pinning and clicking outside closes the pinned legend.
    fireEvent.click(trigger);
    await screen.findByTestId("tasks-legend-popover");
    expect(trigger).toHaveAttribute("data-pinned", "true");
    fireEvent.pointerDown(document.body);
    fireEvent.mouseDown(document.body);
    fireEvent.click(document.body);
    await waitFor(() => expect(screen.queryByTestId("tasks-legend-popover")).toBeNull());
    expect(trigger).not.toHaveAttribute("data-pinned");
  });

  it("omits duplicate elapsed time when a running step has no status text", () => {
    vi.useFakeTimers();
    try {
      const start = status(1, "build", "started");
      vi.setSystemTime((start.created_at + 95) * 1000);
      showJournal([journalPlan(0, ["build"]), start]);
      setSession({ sessionStatus: "running" });
      renderPanel();
      const row = screen.getByTestId("tasks-row");
      expect(row).toHaveTextContent("In progress for 1m 35s");
      expect(within(row).getAllByText("1m 35s")).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows Respond in the chat instead of stale started text when a live prompt pauses a running step", () => {
    showJournal([journalPlan(0, ["build"]), status(1, "build", "started", "Running unit tests")]);
    setSession({
      sessionStatus: "running",
      blocks: [
        {
          id: "e1",
          type: "elicitation",
          elicitationId: "e1",
          mode: "form",
          message: "Approve?",
          status: "pending",
        },
      ] as unknown as ConversationState["blocks"],
    });
    renderPanel();
    const row = screen.getByTestId("tasks-row");
    expect(row).toHaveAttribute("data-state", "needs_input");
    expect(row).toHaveTextContent("Waiting for you · Respond in the chat");
    expect(row.textContent).not.toContain("Running unit tests");
  });

  it("scopes step history after an explicit plan clear when a step ID is reused", () => {
    showJournal([
      journalPlan(0, ["ship"]),
      status(1, "ship", "started", "Old attempt"),
      status(2, "ship", "done", "Old finish"),
      journalEntry(3, {
        kind: "plan",
        content: { name: "", version: 2, source: "agent", steps: [], cleared: true },
      }),
      journalPlan(4, ["ship"]),
      status(5, "ship", "started", "Fresh attempt"),
    ]);
    setSession({ sessionStatus: "running" });
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Show ship history" }));
    const history = screen.getByRole("list", { name: "ship history" });
    expect(history).toHaveTextContent("Fresh attempt");
    expect(history.textContent).not.toContain("Old attempt");
    expect(history.textContent).not.toContain("Old finish");
    expect(within(history).queryByTestId("tasks-history-restart")).toBeNull();
  });

  it("shows the empty view after an explicit plan clear when native todos are empty", () => {
    showJournal([
      journalPlan(0, ["ship"]),
      status(1, "ship", "done"),
      journalEntry(2, {
        kind: "plan",
        content: { name: "", version: 2, source: "agent", steps: [], cleared: true },
      }),
    ]);
    setSession({ todos: [] });
    renderPanel();
    expect(screen.getByText("No tasks yet")).toBeInTheDocument();
    expect(screen.queryByTestId("tasks-row")).toBeNull();
  });

  it("renders a queued step with Clock glyph, amber color, summary count, no play button on idle, and Start now recheck", async () => {
    const taskAction = vi.fn();
    const withdraw = registerTaskAction("conv", taskAction);
    try {
      showJournal([
        journalPlan(0, ["hold"], ["after", ["hold"]]),
        status(1, "hold", "queued", "Waiting for child slot"),
      ]);
      setSession({ sessionStatus: "idle" });
      renderPanel();

      const toggle = screen.getByTestId("tasks-queued-toggle");
      expect(toggle).toHaveTextContent("Queued (1)");
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      expect(screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId)).toEqual([
        "after",
      ]);
      expect(screen.queryByText("Waiting for child slot")).toBeNull();

      fireEvent.click(toggle);
      expect(toggle).toHaveAttribute("aria-expanded", "true");
      const rows = screen.getAllByTestId("tasks-row");
      const hold = rows.find((row) => row.dataset.stepId === "hold")!;
      const after = rows.find((row) => row.dataset.stepId === "after")!;
      expect(hold).toHaveAttribute("data-state", "queued");
      const glyph = within(hold).getByRole("img", { name: "Queued" });
      expect(glyph).toHaveClass("text-amber-600");
      expect(glyph.querySelector("svg.lucide-clock")).not.toBeNull();
      expect(within(hold).getByText("Waiting for child slot")).toBeInTheDocument();
      expect(within(after).getByText("Waiting for hold to finish")).toBeInTheDocument();

      expect(screen.getByTestId("tasks-summary")).toHaveTextContent("0 / 2 completed");
      expect(screen.getByText("1 queued")).toBeInTheDocument();
      expect(screen.queryByTestId("tasks-paused")).toBeNull();
      expect(screen.queryByTestId("plan-continue")).toBeNull();

      // Clicking the queued row opens its chat marker.
      expect(within(hold).getByTestId("tasks-row-show-in-chat")).toBeInTheDocument();

      // Hover card shows Queued and the hold reason.
      fireEvent.focus(screen.getAllByTestId("tasks-progress-segment")[0]);
      const card = await screen.findByTestId("tasks-progress-card");
      expect(card).toHaveTextContent(/Queued ·/);
      expect(card).toHaveTextContent("Waiting for child slot");

      // The ⋯ menu offers Start now and sends recheck (not Run).
      fireEvent.pointerDown(within(hold).getByTestId("tasks-row-menu"), { button: 0 });
      const startNow = await screen.findByTestId("tasks-row-recheck");
      expect(startNow).toHaveTextContent("Start now");
      fireEvent.click(startNow);
      expect(taskAction).toHaveBeenCalledWith("recheck", "hold");
    } finally {
      withdraw();
    }
  });

  it("renders mother plans strictly in 5 states with clickable linked chips, pinned child waits, and +N overflow", () => {
    const child = (
      id: string,
      session_name: string,
      overrides: Partial<ChildSessionInfo> = {},
    ): ChildSessionInfo => ({
      id,
      title: `worker:${session_name}`,
      task_summary: null,
      tool: "worker",
      session_name,
      current_task_status: "completed",
      busy: false,
      last_message_preview: null,
      pending_elicitations_count: 0,
      ...overrides,
    });
    const dispatch = (position: number, step: string, sid: string) =>
      journalEntry(position, {
        kind: "dispatch",
        step,
        author: { type: "omnigent" },
        content: { session_id: sid },
      });

    vi.mocked(useChildSessions).mockReturnValue({
      children: [
        child("c-run", "build-worker", { busy: true, current_task_status: "in_progress" }),
        child("c-idle", "gate-worker", { busy: false }),
        child("c-wait", "review-worker", { busy: true, pending_elicitations_count: 1 }),
        child("c-arch", "old-worker", { busy: false, archived: true }),
        child("c-extra-1", "extra-1", { busy: true }),
        child("c-extra-2", "extra-2", { busy: true }),
      ],
    } as never);

    showJournal(
      [
        journalPlan(
          0,
          ["build"],
          ["gate"],
          ["review"],
          ["arch"],
          ["unlinked"],
          ["multi"],
          ["done-step"],
        ),
        dispatch(1, "build", "c-run"),
        dispatch(2, "gate", "c-idle"),
        dispatch(3, "review", "c-wait"),
        dispatch(4, "arch", "c-arch"),
        dispatch(5, "multi", "c-run"),
        dispatch(6, "multi", "c-extra-1"),
        dispatch(7, "multi", "c-extra-2"),
        status(8, "done-step", "done", "Verified output"),
      ],
      {
        linkedSessions: {
          "c-arch": { id: "c-arch", title: "worker:old-worker", archived: true, busy: false },
        },
      },
    );
    setSession({ sessionStatus: "idle" });
    renderPanel();

    const toggle = screen.getByTestId("tasks-queued-toggle");
    expect(toggle).toHaveTextContent("Queued (2)");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    const foldedRows = screen.getAllByTestId("tasks-row");
    expect(foldedRows).toHaveLength(5);
    expect(foldedRows.some((row) => row.dataset.stepId === "arch")).toBe(false);
    expect(foldedRows.some((row) => row.dataset.stepId === "unlinked")).toBe(false);

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const rows = screen.getAllByTestId("tasks-row");
    expect(rows).toHaveLength(7);
    // Derived child wait row ("review") is pinned first!
    expect(rows[0]).toHaveAttribute("data-step-id", "review");
    expect(rows[0]).toHaveAttribute("data-state", "needs_input");
    expect(rows[0]).toHaveTextContent("Waiting for you · Waiting on linked session");
    // Open session button rendered directly instead of I've handled this.
    expect(within(rows[0]).getByTestId("tasks-row-open-linked-session")).toBeInTheDocument();
    expect(within(rows[0]).queryByText("I've handled this")).toBeNull();

    const byStep = Object.fromEntries(rows.map((row) => [row.dataset.stepId, row]));
    expect(byStep.build).toHaveAttribute("data-state", "running");
    expect(byStep.gate).toHaveAttribute("data-state", "running");
    expect(byStep.gate).toHaveTextContent("Linked session idle, awaiting parent");
    expect(byStep.arch).toHaveAttribute("data-state", "queued");
    expect(byStep.arch).toHaveTextContent("Linked session archived");
    expect(byStep.unlinked).toHaveAttribute("data-state", "queued");
    expect(byStep.unlinked).toHaveTextContent("Waiting for a session");
    expect(byStep["done-step"]).toHaveAttribute("data-state", "done");

    // Never shows Ready to start or Paused on mother plan.
    expect(screen.queryByText("Ready to start")).toBeNull();
    expect(screen.queryByTestId("tasks-paused")).toBeNull();

    // Multi-session overflow +1 expands inline and moves focus to the newly revealed chip; clicking chip navigates to /c/<id>.
    const multiRow = byStep.multi!;
    expect(within(multiRow).getAllByTestId("tasks-linked-session-chip")).toHaveLength(2);
    const overflowBtn = within(multiRow).getByTestId("tasks-linked-session-overflow");
    overflowBtn.focus();
    fireEvent.click(overflowBtn);
    const revealedChips = within(multiRow).getAllByTestId("tasks-linked-session-chip");
    expect(revealedChips).toHaveLength(3);
    expect(revealedChips[2]).toHaveFocus();

    fireEvent.click(within(rows[0]).getByTestId("tasks-row-open-linked-session"));
    expect(screen.getByTestId("search")).toHaveAttribute("data-pathname", "/c/c-wait");

    fireEvent.click(within(byStep.build!).getByTestId("tasks-linked-session-chip"));
    expect(screen.getByTestId("search")).toHaveAttribute("data-pathname", "/c/c-run");

    // Legend shows ONLY the 5 mother-plan states.
    fireEvent.click(screen.getByTestId("tasks-legend-trigger"));
    const legend = screen.getByTestId("tasks-legend-popover");
    for (const allowed of ["In progress", "Waiting for you", "Queued", "Completed", "Failed"]) {
      expect(within(legend).getByText(allowed)).toBeInTheDocument();
    }
    for (const forbidden of ["Ready", "Not started", "Paused", "Can't start"]) {
      expect(within(legend).queryByText(forbidden)).toBeNull();
    }
  });

  it("ignores stale status text when derived mother-plan state supersedes it", () => {
    const dispatch = (position: number, step: string, sid: string) =>
      journalEntry(position, {
        kind: "dispatch",
        step,
        author: { type: "omnigent" },
        content: { session_id: sid },
      });

    vi.mocked(useChildSessions).mockReturnValue({
      children: [
        {
          id: "c-run",
          title: "worker:runner",
          task_summary: null,
          tool: "worker",
          session_name: "runner",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "c-arch",
          title: "worker:archived",
          task_summary: null,
          tool: "worker",
          session_name: "archived",
          current_task_status: "completed",
          busy: false,
          archived: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    } as never);

    showJournal([
      journalPlan(0, ["arch-stale"], ["run-stale"]),
      dispatch(1, "arch-stale", "c-arch"),
      status(2, "arch-stale", "started", "Running tests"),
      dispatch(3, "run-stale", "c-run"),
      status(4, "run-stale", "queued", "Waiting for slot"),
    ]);
    setSession({ sessionStatus: "idle" });
    renderPanel();

    const toggle = screen.getByTestId("tasks-queued-toggle");
    expect(toggle).toHaveTextContent("Queued (1)");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId)).toEqual([
      "run-stale",
    ]);

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const rows = screen.getAllByTestId("tasks-row");
    const byStep = Object.fromEntries(rows.map((row) => [row.dataset.stepId, row]));

    expect(byStep["arch-stale"]).toHaveAttribute("data-state", "queued");
    expect(byStep["arch-stale"]).toHaveTextContent("Linked session archived");
    expect(byStep["arch-stale"]).not.toHaveTextContent("Running tests");

    expect(byStep["run-stale"]).toHaveAttribute("data-state", "running");
    expect(byStep["run-stale"]).toHaveTextContent("In progress");
    expect(byStep["run-stale"]).not.toHaveTextContent("Waiting for slot");
  });

  it("limits mother detection to current steps and known top-level identity, separates unlinked worker activity, and omits manual receipt", async () => {
    const dispatch = (position: number, step: string, sid: string) =>
      journalEntry(position, {
        kind: "dispatch",
        step,
        author: { type: "omnigent" },
        content: { session_id: sid },
      });

    // Replanned-away dispatch on old step never triggers motherPlan on current plan steps.
    showJournal([journalPlan(0, ["old"]), dispatch(1, "old", "c-old"), journalPlan(2, ["fresh"])]);
    setSession({ sessionStatus: "idle" });
    const replanView = renderPanel();
    expect(screen.getByText("Ready to start")).toBeInTheDocument();
    replanView.unmount();

    // Under QueryClientProvider, unloaded ["session", id] waits before resolving motherPlan.
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    showJournal([journalPlan(0, ["fresh"]), dispatch(1, "fresh", "c-1")]);
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/c/conv"]}>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByText("Ready to start")).toBeInTheDocument();
    act(() => {
      qc.setQueryData(["session", "conv"], { id: "conv", parentSessionId: null });
    });
    await waitFor(() =>
      expect(screen.getByTestId("tasks-queued-toggle")).toHaveTextContent("Queued (1)"),
    );
    const queuedToggle = screen.getByTestId("tasks-queued-toggle");
    expect(queuedToggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("tasks-row")).toBeNull();
    fireEvent.click(queuedToggle);
    expect(screen.getByTestId("tasks-row")).toHaveAttribute("data-state", "queued");
    expect(screen.getByText("Linked session unavailable")).toBeInTheDocument();
    cleanup();

    // Busy child alone keeps unlinked mother started step queued, and mother manual_receipt hides "I've handled this".
    vi.mocked(useChildSessions).mockReturnValue({
      children: [
        {
          id: "c-linked",
          title: "worker:linked",
          task_summary: null,
          tool: "worker",
          session_name: "linked",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "c-worker",
          title: "worker:bg",
          task_summary: null,
          tool: "worker",
          session_name: "bg",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    } as never);
    const manualWait = status(3, "manual", "needs_input", "Confirm manually");
    Object.assign(manualWait.content, { user_action: "manual_receipt", message_id: "msg-1" });
    showJournal([
      {
        ...journalPlan(0, ["linked"], ["unlinked"], ["manual"]),
        content: {
          name: "Plan",
          steps: [
            { id: "linked", name: "linked", goal: "Run child", depends_on: [] },
            { id: "unlinked", name: "unlinked", goal: "Wait turn", depends_on: [] },
            { id: "manual", name: "manual", goal: "Manual check", depends_on: [] },
          ],
        },
      },
      dispatch(1, "linked", "c-linked"),
      status(2, "unlinked", "started", "Started earlier"),
      manualWait,
    ]);
    const send = vi.fn().mockResolvedValue(true);
    let withdraw!: () => void;
    act(() => {
      withdraw = registerTaskReceipt("conv", send);
    });
    onTestFinished(() => act(withdraw));
    setSession({ sessionStatus: "idle" });
    renderPanel();
    const toggle = screen.getByTestId("tasks-queued-toggle");
    expect(toggle).toHaveTextContent("Queued (1)");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId)).not.toContain(
      "unlinked",
    );
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const rows = screen.getAllByTestId("tasks-row");
    const byStep = Object.fromEntries(rows.map((row) => [row.dataset.stepId, row]));
    expect(byStep.linked).toHaveAttribute("data-state", "running");
    expect(byStep.manual).toHaveAttribute("data-state", "needs_input");
    expect(byStep.unlinked).toHaveAttribute("data-state", "queued");
    expect(screen.queryByText("I've handled this")).toBeNull();
  });

  it("hides stale started text from HoverCard when unlinked mother step waits on a live prompt", async () => {
    vi.mocked(useChildSessions).mockReturnValue({
      children: [
        {
          id: "c-child",
          title: "worker:step",
          task_summary: null,
          tool: "worker",
          session_name: "step",
          current_task_status: null,
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    } as never);
    showJournal([
      {
        ...journalPlan(0, ["build"]),
        content: {
          name: "Plan",
          steps: [{ id: "build", name: "build", goal: "Ship binary", depends_on: [] }],
        },
      },
      status(1, "build", "started", "Working on build"),
    ]);
    setSession({
      sessionStatus: "idle",
      blocks: [
        {
          type: "elicitation",
          elicitationId: "own-prompt",
          status: "pending",
          message: "Confirm?",
        },
      ] as unknown as ConversationState["blocks"],
    });
    renderPanel();
    const row = screen.getByTestId("tasks-row");
    expect(row).toHaveAttribute("data-state", "needs_input");
    fireEvent.focus(screen.getByTestId("tasks-progress-segment"));
    const card = await screen.findByTestId("tasks-progress-card");
    expect(card).toHaveTextContent("Waiting for you");
    expect(card).toHaveTextContent("Ship binary");
    expect(card).not.toHaveTextContent("Working on build");
  });

  it("prefers fresh polled journalLinked status over stale sidebar loadedPages rows", () => {
    const peerId = "p".repeat(32);
    vi.mocked(useOptionalLoadedConversations).mockReturnValue({
      ...conversationPage([
        conversation(peerId, { status: "running", pending_elicitations_count: 0 }),
      ]).data!,
      pageParams: [undefined],
    });
    showJournal(
      [
        journalPlan(0, ["deploy"]),
        journalEntry(1, {
          kind: "dispatch",
          step: "deploy",
          author: { type: "omnigent" },
          content: { session_id: peerId },
        }),
      ],
      {
        linkedSessions: {
          [peerId]: {
            id: peerId,
            title: "peer:deploy",
            busy: false,
            archived: false,
            pending_elicitations_count: 1,
          },
        },
      },
    );
    setSession({ sessionStatus: "idle" });
    renderPanel();
    const row = screen.getByTestId("tasks-row");
    expect(row).toHaveAttribute("data-state", "needs_input");
    expect(row).toHaveTextContent("Waiting for you · Waiting on linked session");
    expect(within(row).getByTestId("tasks-row-open-linked-session")).toBeInTheDocument();
  });

  it("folds queued steps and completed steps independently on a large mother plan", () => {
    vi.mocked(useChildSessions).mockReturnValue({
      children: [
        {
          id: "worker-1",
          title: "worker:worker-1",
          task_summary: null,
          tool: "worker",
          session_name: "worker-1",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    } as never);
    showJournal([
      journalPlan(
        0,
        ["running-step"],
        ["needs-step"],
        ["failed-step"],
        ["queued-a"],
        ["queued-b"],
        ["done-a"],
        ["done-b"],
        ["done-c"],
        ["queued-c"],
        ["queued-d"],
      ),
      status(1, "running-step", "started", "Working"),
      status(2, "needs-step", "needs_input", "Waiting for you"),
      status(3, "failed-step", "failed", "Failed"),
      status(4, "done-a", "done"),
      status(5, "done-b", "done"),
      status(6, "done-c", "done"),
    ]);
    setSession({ sessionStatus: "idle" });
    renderPanel();

    const order = () => screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId);
    expect(order()).toEqual(["running-step", "needs-step", "failed-step"]);
    const queuedToggle = screen.getByTestId("tasks-queued-toggle");
    expect(queuedToggle).toHaveTextContent("Queued (4)");
    expect(queuedToggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByRole("button", { name: "Show completed (3)" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );

    fireEvent.click(queuedToggle);
    expect(queuedToggle).toHaveAttribute("aria-expanded", "true");
    expect(order()).toEqual([
      "running-step",
      "needs-step",
      "failed-step",
      "queued-a",
      "queued-b",
      "queued-c",
      "queued-d",
    ]);
    expect(screen.getByRole("button", { name: "Show completed (3)" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(order()).not.toContain("done-a");

    fireEvent.click(queuedToggle);
    expect(queuedToggle).toHaveAttribute("aria-expanded", "false");
    expect(order()).toEqual(["running-step", "needs-step", "failed-step"]);
  });

  it("expands queued steps and flashes a queued row when its progress segment is clicked", async () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      showJournal([journalPlan(0, ["hold"]), status(1, "hold", "queued", "Waiting")]);
      renderPanel();
      const toggle = screen.getByTestId("tasks-queued-toggle");
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByTestId("tasks-row")).toBeNull();

      fireEvent.click(screen.getByTestId("tasks-progress-segment"));
      await waitFor(() => expect(toggle).toHaveAttribute("aria-expanded", "true"));
      const row = await screen.findByTestId("tasks-row");
      await waitFor(() => expect(row).toHaveAttribute("data-flash", "true"));
      expect(row).toHaveAttribute("data-step-id", "hold");
      expect(scrollIntoView.mock.contexts[0]).toBe(row);
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("resets queued expansion when the conversation changes or the plan clears and restarts", () => {
    showJournal([journalPlan(0, ["hold"]), status(1, "hold", "queued", "Waiting")]);
    const { rerender } = renderPanel();
    const order = () => screen.queryAllByTestId("tasks-row").map((row) => row.dataset.stepId);
    const toggle = () => screen.getByTestId("tasks-queued-toggle");

    fireEvent.click(toggle());
    expect(toggle()).toHaveAttribute("aria-expanded", "true");
    expect(order()).toEqual(["hold"]);

    rerender(
      <>
        <TasksPanel conversationId="next" active />
        <SearchProbe />
      </>,
    );
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(order()).toEqual([]);

    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle());
    expect(toggle()).toHaveAttribute("aria-expanded", "true");

    showJournal([
      journalPlan(0, ["hold"]),
      status(1, "hold", "queued", "Waiting"),
      journalEntry(2, {
        kind: "plan",
        content: { name: "", version: 2, source: "agent", steps: [], cleared: true },
      }),
      journalPlan(3, ["hold"]),
      status(4, "hold", "queued", "Waiting again"),
    ]);
    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(order()).toEqual([]);
    fireEvent.click(toggle());
    expect(toggle()).toHaveAttribute("aria-expanded", "true");

    showJournal([
      journalPlan(0, ["hold"]),
      status(1, "hold", "queued", "Waiting"),
      journalEntry(6, { kind: "plan_status", content: { status: "started" } }),
      journalPlan(7, ["hold"]),
      status(8, "hold", "queued", "Waiting after restart"),
    ]);
    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(order()).toEqual([]);
  });

  it("preserves row history expansion and focus when an expanded queued step starts running", () => {
    setSession({ sessionStatus: "running" });
    showJournal([journalPlan(0, ["hold"]), status(1, "hold", "queued", "Queued note")]);
    const { rerender } = renderPanel();

    fireEvent.click(screen.getByTestId("tasks-queued-toggle"));
    expect(screen.getByTestId("tasks-row")).toHaveAttribute("data-state", "queued");
    const historyBtn = screen.getByTestId("tasks-row-history");
    historyBtn.focus();
    fireEvent.click(historyBtn);
    expect(historyBtn).toHaveAttribute("aria-expanded", "true");
    expect(document.activeElement).toBe(historyBtn);

    showJournal([
      journalPlan(0, ["hold"]),
      status(1, "hold", "queued", "Queued note"),
      status(2, "hold", "started", "Started now"),
    ]);
    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );

    expect(screen.getByTestId("tasks-row")).toHaveAttribute("data-state", "running");
    const updatedHistoryBtn = screen.getByTestId("tasks-row-history");
    expect(updatedHistoryBtn).toBe(historyBtn);
    expect(updatedHistoryBtn).toHaveAttribute("aria-expanded", "true");
    expect(document.activeElement).toBe(updatedHistoryBtn);
  });

  it("pins user_card waits with deep-link jump, clears live answers, folds timer and peer waits", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const plan = journalPlan(0, ["card-step"], ["timer-step"], ["peer-step"], ["peer-err"]);
    const stepWaits = {
      "card-step": [
        {
          kind: "user_card" as const,
          id: "elicit_async_1",
          active: true,
          elicitation_id: "elicit_async_1",
          qid: "qa1b2c3",
        },
      ],
      "timer-step": [
        {
          kind: "timer" as const,
          id: "timer_1",
          active: true,
          fire_at: nowSec + 600,
        },
      ],
      "peer-step": [
        {
          kind: "peer_message" as const,
          id: "peer_1",
          active: true,
          peer_session_id: "peer-conv-1",
        },
      ],
      "peer-err": [
        {
          kind: "peer_message" as const,
          id: "peer_2",
          active: false,
          peer_session_id: "peer-conv-1",
          terminal_state: "expired",
        },
      ],
    };
    const linkedSessions = {
      "peer-conv-1": {
        id: "peer-conv-1",
        title: "core-peer",
        archived: false,
        busy: false,
        pending_elicitations_count: 0,
      },
    };
    setSession({
      blocks: [
        {
          type: "elicitation",
          elicitationId: "elicit_async_1",
          status: "pending",
          phase: "async_question",
          asyncKind: "question",
          isBlocking: false,
        },
      ] as unknown as ConversationState["blocks"],
      loadingConversation: false,
    });
    showJournal([plan], { stepWaits, linkedSessions, hydrated: true });
    const { rerender } = renderPanel();

    const rows = screen.getAllByTestId("tasks-row");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveAttribute("data-step-id", "card-step");
    expect(rows[0]).toHaveAttribute("data-state", "needs_input");
    expect(rows[0]).toHaveTextContent("Answer card #qa1b2c3");
    fireEvent.click(rows[0].querySelector('[data-testid="tasks-row-show-in-chat"]')!);
    expect(screen.getByTestId("search").textContent).toContain("message=elicit_async_1");

    const queuedToggle = screen.getByTestId("tasks-queued-toggle");
    expect(queuedToggle).toHaveTextContent("Queued (3)");
    fireEvent.click(queuedToggle);
    expect(document.querySelector('[data-step-id="timer-step"]')?.textContent).toMatch(
      /Queued until \d{2}:\d{2}/,
    );
    expect(document.querySelector('[data-step-id="peer-step"]')?.textContent).toContain(
      "Waiting for core-peer reply",
    );
    expect(document.querySelector('[data-step-id="peer-err"]')?.textContent).toContain(
      "Peer reply failed: expired (core-peer)",
    );

    // Answering the live elicitation block clears needs_input immediately without reload.
    setSession({
      blocks: [
        {
          type: "elicitation",
          elicitationId: "elicit_async_1",
          status: "responded",
          phase: "async_question",
          asyncKind: "question",
          isBlocking: false,
        },
      ] as unknown as ConversationState["blocks"],
      loadingConversation: false,
    });
    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByTestId("tasks-queued-toggle")).toHaveTextContent("Queued (3)");
    expect(document.querySelector('[data-step-id="card-step"]')?.getAttribute("data-state")).toBe(
      "ready",
    );
  });

  it("pins a new answer card once while preserving the group's collapsed state", async () => {
    const read = vi.spyOn(workBlocks, "fetchWorkBlocks").mockRejectedValue(new Error("Offline"));
    onTestFinished(() => {
      read.mockRestore();
    });
    const plan = journalPlan(0, ["other"], ["ask"]);
    plan.content.work_blocks_v1 = [
      { block_id: "a", title: "Build", kind: "delivery", steps: ["other", "ask"] },
    ];
    showJournal([plan]);
    const ui = renderPanel();
    await screen.findByText("Source unavailable");
    const group = screen.getByRole("button", { name: /Build/ });
    if (group.getAttribute("aria-expanded") === "false") fireEvent.click(group);
    fireEvent.click(group);
    showJournal([plan, status(1, "ask", "needs_input")], {
      stepWaits: {
        ask: [{ kind: "user_card", id: "card", active: true, elicitation_id: "card", qid: "q1" }],
      },
      hydrated: true,
    });
    ui.rerender(<TasksPanel conversationId="conv" active />);
    expect(group).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("tasks-row")).toHaveTextContent("Answer card #q1");
    fireEvent.click(group);
    expect(screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId)).toEqual([
      "ask",
      "other",
    ]);
  });

  it("keeps overdue durable timers queued and continues bounded refreshes", async () => {
    vi.useFakeTimers();
    try {
      const nowSec = Math.floor(Date.now() / 1000);
      const plan = journalPlan(0, ["dur-step"]);
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const refreshWaits = vi.fn();
      showJournal([plan], {
        refreshWaits,
        stepWaits: {
          "dur-step": [
            {
              kind: "timer",
              id: "timer_dur_overdue",
              active: true,
              durable: true,
              fire_at: nowSec - 60,
            },
          ],
        },
        hydrated: true,
      });
      const preview = renderHook(() => useSessionTasks("conv", true), {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>
            <MemoryRouter>{children}</MemoryRouter>
          </QueryClientProvider>
        ),
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_000);
      });
      expect(refreshWaits).not.toHaveBeenCalled();
      preview.unmount();
      render(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/c/conv"]}>
            <TasksPanel conversationId="conv" active />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      fireEvent.click(screen.getByTestId("tasks-queued-toggle"));
      expect(document.querySelector('[data-step-id="dur-step"]')?.textContent).toMatch(
        /Queued until \d{2}:\d{2}/,
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_000);
      });
      expect(refreshWaits).toHaveBeenCalledTimes(1);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_000);
      });
      expect(refreshWaits).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });
  it("expands completed steps underneath queued toggle in the 44-task shape without interleaving", () => {
    vi.mocked(useChildSessions).mockReturnValue({
      children: [
        {
          id: "worker-1",
          title: "worker:active-0",
          task_summary: null,
          tool: "worker",
          session_name: "active-0",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    } as never);
    const steps: [string][] = [];
    for (let index = 0; index < 14; index += 1) {
      if (index < 7) steps.push([`active-${index}`]);
      steps.push([`done-${index}`]);
    }
    for (let index = 0; index < 23; index += 1) steps.push([`queued-${index}`]);
    const entries: JournalEntry[] = [journalPlan(0, ...steps)];
    let pos = 1;
    for (let index = 0; index < 14; index += 1) {
      entries.push(status(pos++, `done-${index}`, "done"));
    }
    for (let index = 0; index < 7; index += 1) {
      entries.push(status(pos++, `active-${index}`, "started", "Running"));
    }
    showJournal(entries);
    setSession({ sessionStatus: "running" });
    renderPanel();

    const list = screen.getByLabelText("Tasks");
    expect(list).toHaveAttribute("data-view", "grouped");
    const queuedToggle = screen.getByTestId("tasks-queued-toggle");
    const completedToggle = screen.getByTestId("tasks-completed-toggle");
    expect(queuedToggle).toHaveTextContent("Queued (23)");
    expect(completedToggle).toHaveTextContent("Show completed (14)");
    expect(
      Boolean(
        queuedToggle.compareDocumentPosition(completedToggle) & Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);

    const rowIds = () => screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId);
    expect(rowIds()).toEqual(Array.from({ length: 7 }, (_, idx) => `active-${idx}`));

    fireEvent.click(completedToggle);
    expect(completedToggle).toHaveTextContent("Hide completed (14)");
    const expandedRows = screen.getAllByTestId("tasks-row");
    expect(expandedRows).toHaveLength(21);
    expect(expandedRows.slice(0, 7).every((row) => row.dataset.state === "running")).toBe(true);
    expect(expandedRows.slice(7).every((row) => row.dataset.state === "done")).toBe(true);
    expect(
      Boolean(
        completedToggle.compareDocumentPosition(expandedRows[7]!) &
        Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(
      Boolean(
        expandedRows[6]!.compareDocumentPosition(queuedToggle) & Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
  });

  it("switches to ungrouped chronological all view, unpins waits, and restores all fold combinations", async () => {
    const user = userEvent.setup();
    const taskAction = vi.fn();
    let withdrawAction!: () => void;
    act(() => {
      withdrawAction = registerTaskAction("conv", taskAction);
    });
    onTestFinished(() => act(withdrawAction));

    const base = Math.floor(Date.now() / 1000) - 3600;
    const entries: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: base,
        content: {
          name: "Mixed chronology",
          version: 1,
          steps: [
            { id: "pinned-wait", name: "Pinned wait", goal: null, depends_on: [] },
            { id: "retried", name: "Retried step", goal: null, depends_on: [] },
            { id: "queued-entry", name: "Queued entry", goal: null, depends_on: [] },
            { id: "tie-a", name: "Tie A", goal: null, depends_on: [] },
            { id: "tie-b", name: "Tie B", goal: null, depends_on: [] },
            { id: "failed-step", name: "Failed step", goal: null, depends_on: [] },
            { id: "plan-only", name: "Plan only", goal: null, depends_on: [] },
            { id: "done-a", name: "Done A", goal: null, depends_on: [] },
            { id: "done-b", name: "Done B", goal: null, depends_on: [] },
          ],
        },
      }),
      journalEntry(1, {
        kind: "status",
        step: "retried",
        created_at: base + 10,
        content: { status: "started", text: "Attempt 1" },
      }),
      journalEntry(2, {
        kind: "status",
        step: "retried",
        created_at: base + 20,
        content: { status: "failed", text: "Transient" },
      }),
      journalEntry(3, {
        kind: "status",
        step: "done-a",
        created_at: base + 30,
        content: { status: "started", text: "Start A" },
      }),
      journalEntry(4, {
        kind: "status",
        step: "tie-b",
        created_at: base + 50,
        content: { status: "started", text: "Start tie B" },
      }),
      journalEntry(5, {
        kind: "status",
        step: "tie-a",
        created_at: base + 50,
        content: { status: "started", text: "Start tie A" },
      }),
      journalEntry(6, {
        kind: "status",
        step: "pinned-wait",
        created_at: base + 100,
        content: {
          status: "needs_input",
          text: "Answer me",
          user_action: "reply_only",
          message_id: "msg-wait",
        },
      }),
      journalEntry(7, {
        kind: "status",
        step: "queued-entry",
        created_at: base + 50,
        content: { status: "queued", text: "Waiting slot" },
      }),
      journalEntry(8, {
        kind: "status",
        step: "done-a",
        created_at: base + 150,
        content: { status: "done", text: "Done A" },
      }),
      journalEntry(9, {
        kind: "status",
        step: "retried",
        created_at: base + 200,
        content: { status: "started", text: "Attempt 2" },
      }),
      journalEntry(10, {
        kind: "status",
        step: "failed-step",
        created_at: base + 220,
        content: { status: "failed", text: "Broke" },
      }),
      journalEntry(11, {
        kind: "status",
        step: "done-b",
        created_at: base + 240,
        content: { status: "done", text: "Done B" },
      }),
    ];
    showJournal(entries);
    setSession({ sessionStatus: "running" });
    renderPanel();

    const rowIds = () => screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId);
    const viewToggle = screen.getByTestId("tasks-view-toggle");
    const queuedToggle = () => screen.getByTestId("tasks-queued-toggle");
    const completedToggle = () => screen.getByTestId("tasks-completed-toggle");
    const expectedChronological = [
      "plan-only",
      "retried",
      "done-a",
      "queued-entry",
      "tie-a",
      "tie-b",
      "pinned-wait",
      "failed-step",
      "done-b",
    ];

    // Check all four fold combinations across All view round-trips.
    const assertRoundTrip = async (wantQueued: boolean, wantCompleted: boolean) => {
      if ((queuedToggle().getAttribute("aria-expanded") === "true") !== wantQueued) {
        await user.click(queuedToggle());
      }
      if ((completedToggle().getAttribute("aria-expanded") === "true") !== wantCompleted) {
        await user.click(completedToggle());
      }
      expect(queuedToggle()).toHaveAttribute("aria-expanded", String(wantQueued));
      expect(completedToggle()).toHaveAttribute("aria-expanded", String(wantCompleted));

      viewToggle.focus();
      await user.keyboard("{Enter}");
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      expect(viewToggle).toHaveTextContent("Group by status");
      expect(screen.queryByTestId("tasks-queued-toggle")).toBeNull();
      expect(screen.queryByTestId("tasks-completed-toggle")).toBeNull();
      // Plan-only (100) precedes first start (110); queued-entry ties with tie-a/tie-b at 150 in plan order.
      expect(rowIds()).toEqual(expectedChronological);
      expect(screen.getByTestId("tasks-summary")).toHaveTextContent("2 / 9 completed");

      await user.keyboard(" ");
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");
      expect(viewToggle).toHaveTextContent("Show all tasks");
      expect(queuedToggle()).toHaveAttribute("aria-expanded", String(wantQueued));
      expect(completedToggle()).toHaveAttribute("aria-expanded", String(wantCompleted));
    };
    await assertRoundTrip(false, false);
    await assertRoundTrip(true, false);
    await assertRoundTrip(false, true);
    await assertRoundTrip(true, true);

    // Preserve row menu actions, history expansion, and chat deep links inside All view.
    await user.click(viewToggle);
    const pinnedEl = screen
      .getAllByTestId("tasks-row")
      .find((row) => row.dataset.stepId === "pinned-wait")!;
    fireEvent.click(within(pinnedEl).getByTestId("tasks-row-show-in-chat"));
    expect(screen.getByTestId("search").textContent).toContain("message=msg-wait");

    const failedEl = screen
      .getAllByTestId("tasks-row")
      .find((row) => row.dataset.stepId === "failed-step")!;
    await user.click(within(failedEl).getByTestId("tasks-row-menu"));
    await user.click(screen.getByTestId("tasks-row-retry"));
    expect(taskAction).toHaveBeenCalledWith("retry", "Failed step");

    const retriedEl = screen
      .getAllByTestId("tasks-row")
      .find((row) => row.dataset.stepId === "retried")!;
    await user.click(within(retriedEl).getByTestId("tasks-row-history"));
    expect(within(retriedEl).getByTestId("tasks-history-restart")).toBeInTheDocument();
  });

  it("jumps to a row in all view without mutating saved grouped fold choices and resets on context change", async () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      const steps: [string][] = Array.from({ length: 9 }, (_, index) => [`step-${index}`]);
      showJournal([
        journalPlan(0, ...steps),
        status(1, "step-0", "done"),
        status(2, "step-1", "queued"),
      ]);
      const { rerender } = renderPanel();

      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");

      act(() => {
        useSessionTasksActions.setState({
          taskToShow: { conversationId: "conv", stepId: "step-0" },
        });
      });
      await waitFor(() => {
        const row = screen.getAllByTestId("tasks-row").find((el) => el.dataset.stepId === "step-0");
        expect(row).toHaveAttribute("data-flash", "true");
        expect(row).toHaveFocus();
      });

      // Clicking a queued progress segment in All view jumps directly without altering saved folds.
      fireEvent.click(screen.getAllByTestId("tasks-progress-segment")[1]!);
      await waitFor(() => {
        const row = screen.getAllByTestId("tasks-row").find((el) => el.dataset.stepId === "step-1");
        expect(row).toHaveAttribute("data-flash", "true");
      });

      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "false");
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute(
        "aria-expanded",
        "false",
      );

      // Preserve saved Completed fold choice when the plan grows from 50 to 51 while in All view.
      const fiftySteps: [string][] = Array.from({ length: 50 }, (_, index) => [`s-${index}`]);
      const fiftyOneSteps: [string][] = Array.from({ length: 51 }, (_, index) => [`s-${index}`]);
      showJournal([
        journalPlan(0, ...fiftySteps),
        status(1, "s-0", "done"),
        status(2, "s-1", "queued"),
      ]);
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      fireEvent.click(screen.getByTestId("tasks-queued-toggle"));
      fireEvent.click(screen.getByTestId("tasks-completed-toggle"));
      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      showJournal([
        journalPlan(0, ...fiftyOneSteps),
        status(1, "s-0", "done"),
        status(2, "s-1", "queued"),
      ]);
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute("aria-expanded", "true");

      // Reset All view when a new scheduled run writes onto the existing plan without plan_status.
      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      showJournal([
        journalPlan(0, ...fiftyOneSteps),
        status(1, "s-0", "done"),
        status(2, "s-1", "queued"),
        status(3, "s-2", "started", "Next scheduled run", "run-next"),
      ]);
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");

      // Re-enter All view and confirm conversation switch, active toggle, and plan clear reset to grouped.
      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      rerender(
        <>
          <TasksPanel conversationId="other-conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");

      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      rerender(
        <>
          <TasksPanel conversationId="other-conv" active={false} />
          <SearchProbe />
        </>,
      );
      rerender(
        <>
          <TasksPanel conversationId="other-conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");

      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      showJournal([
        journalPlan(0, ...steps),
        journalEntry(1, {
          kind: "plan",
          content: { name: "", version: 2, source: "agent", steps: [], cleared: true },
        }),
        journalPlan(2, ...steps),
      ]);
      rerender(
        <>
          <TasksPanel conversationId="other-conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("omits the view toggle for native todo lists and keeps it for a single queued plan step", () => {
    showJournal([]);
    setSession({
      sessionStatus: "running",
      todos: [
        { content: "Native 1", status: "in_progress", activeForm: "Working" },
        { content: "Native 2", status: "pending", activeForm: "" },
      ],
    });
    const { rerender } = renderPanel();
    expect(screen.queryByTestId("tasks-view-toggle")).toBeNull();

    showJournal([journalPlan(0, ["solo"]), status(1, "solo", "queued", "Held")]);
    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByTestId("tasks-view-toggle")).toBeVisible();
    expect(screen.queryByTestId("tasks-completed-toggle")).toBeNull();
  });

  it("follows older cursors through duplicate rows and offers continuation after 20 pages", () => {
    const loadOlder = vi.fn();
    const entries = [journalPlan(0, ["a"], ["b"]), status(3000, "b", "started")];
    const page = (cursor: string, olderError: Error | null = null) =>
      showJournal(entries, { hasOlder: true, olderCursor: cursor, olderError, loadOlder });
    page("p0");
    const view = renderPanel();
    fireEvent.click(screen.getByTestId("tasks-view-toggle"));
    for (let i = 1; i <= 20; i++) {
      page("p" + i);
      view.rerender(<TasksPanel conversationId="conv" active />);
    }
    expect(loadOlder).toHaveBeenCalledTimes(20);
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(loadOlder).toHaveBeenCalledTimes(21);
    page("p20", new Error("History unavailable"));
    view.rerender(<TasksPanel conversationId="conv" active />);
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
    expect(screen.getAllByTestId("tasks-row")).toHaveLength(2);
    expect(loadOlder).toHaveBeenCalledTimes(21);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(loadOlder).toHaveBeenCalledTimes(22);
  });

  it("loads older current-run journal pages in all view until history is contiguous", async () => {
    const initialEntries: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: 50,
        content: {
          name: "Paginated chronology",
          version: 1,
          steps: [
            { id: "a", name: "Step A", goal: null, depends_on: [] },
            { id: "b", name: "Step B", goal: null, depends_on: [] },
          ],
        },
      }),
      journalEntry(110, {
        kind: "status",
        step: "b",
        created_at: 200,
        content: { status: "started", text: "Start B" },
      }),
      journalEntry(120, {
        kind: "status",
        step: "a",
        created_at: 300,
        content: { status: "started", text: "Retry A" },
      }),
    ];
    const olderEntries: JournalEntry[] = [
      journalEntry(1, {
        kind: "status",
        step: "a",
        created_at: 100,
        content: { status: "started", text: "First start A" },
      }),
      journalEntry(2, {
        kind: "status",
        step: "a",
        created_at: 150,
        content: { status: "failed", text: "Failed once" },
      }),
    ];
    let loadedAll = false;
    let rerenderRef: ((ui: React.ReactElement) => void) | null = null;
    const loadOlder = vi.fn(() => {
      loadedAll = true;
      rerenderRef?.(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
    });
    vi.mocked(useSessionJournal).mockImplementation(() => ({
      entries: loadedAll
        ? [initialEntries[0]!, ...olderEntries, initialEntries[1]!, initialEntries[2]!]
        : initialEntries,
      isLoading: false,
      error: null,
      hasOlder: !loadedAll,
      loadingOlder: false,
      loadOlder,
      retry: vi.fn(),
    }));
    setSession({ sessionStatus: "running" });
    const view = renderPanel();
    rerenderRef = view.rerender;

    expect(loadOlder).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("tasks-view-toggle"));
    await waitFor(() => expect(loadOlder).toHaveBeenCalledTimes(1));
    await waitFor(() => {
      expect(screen.getAllByTestId("tasks-row").map((row) => row.dataset.stepId)).toEqual([
        "a",
        "b",
      ]);
    });

    // When entries are contiguous from the latest plan_status boundary, stop even if hasOlder is true.
    const loadOlderContiguous = vi.fn();
    vi.mocked(useSessionJournal).mockReturnValue({
      entries: [
        journalEntry(10, { kind: "plan_status", created_at: 400, content: { status: "started" } }),
        journalEntry(11, {
          kind: "plan",
          created_at: 410,
          content: {
            name: "New run",
            version: 1,
            steps: [
              { id: "a", name: "Step A", goal: null, depends_on: [] },
              { id: "b", name: "Step B", goal: null, depends_on: [] },
            ],
          },
        }),
        journalEntry(12, {
          kind: "status",
          step: "b",
          created_at: 420,
          content: { status: "started", text: "Start B" },
        }),
      ],
      isLoading: false,
      error: null,
      hasOlder: true,
      loadingOlder: false,
      loadOlder: loadOlderContiguous,
      retry: vi.fn(),
    });
    view.rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    fireEvent.click(screen.getByTestId("tasks-view-toggle"));
    await waitFor(() => expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all"));
    expect(loadOlderContiguous).not.toHaveBeenCalled();
  });

  it.each([
    [
      "plan_status",
      journalEntry(4, {
        kind: "plan_status",
        created_at: 40,
        content: { status: "started" },
      }),
    ],
    [
      "cleared plan",
      journalEntry(4, {
        kind: "plan",
        created_at: 40,
        content: { name: "", version: 2, source: "agent", steps: [], cleared: true },
      }),
    ],
  ])(
    "keeps All view and saved folds when pagination prepends an older %s boundary",
    async (_label, olderBoundary) => {
      const steps = Array.from({ length: 9 }, (_, index): [string] => [`step-${index}`]);
      const currentEntries: JournalEntry[] = [
        journalPlan(10, ...steps),
        status(12, "step-0", "done"),
        status(13, "step-1", "queued"),
        status(14, "step-2", "started"),
      ];
      let entries = currentEntries;
      let hasOlder = true;
      const loadOlder = vi.fn(() => {
        entries = [olderBoundary, ...currentEntries];
        hasOlder = false;
      });
      vi.mocked(useSessionJournal).mockImplementation(() => ({
        entries,
        isLoading: false,
        error: null,
        hasOlder,
        loadingOlder: false,
        loadOlder,
        retry: vi.fn(),
      }));
      setSession({ sessionStatus: "running" });
      const view = renderPanel();

      fireEvent.click(screen.getByTestId("tasks-queued-toggle"));
      fireEvent.click(screen.getByTestId("tasks-completed-toggle"));
      expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute("aria-expanded", "true");
      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      await waitFor(() => expect(loadOlder).toHaveBeenCalledTimes(1));
      view.rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");

      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute("aria-expanded", "true");

      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      entries = [
        ...entries,
        journalEntry(20, {
          kind: "plan_status",
          created_at: 200,
          content: { status: "started" },
        }),
      ];
      view.rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");
    },
  );

  it("keeps All view when pagination prepends a missing plan and resets on a real status-only boundary", async () => {
    const currentEntries: JournalEntry[] = [
      status(10, "step-0", "queued"),
      status(11, "step-1", "queued"),
    ];
    let entries = currentEntries;
    let hasOlder = true;
    const loadOlder = vi.fn(() => {
      entries = [journalPlan(4, ["step-0"], ["step-1"]), ...currentEntries];
      hasOlder = false;
    });
    vi.mocked(useSessionJournal).mockImplementation(() => ({
      entries,
      isLoading: false,
      error: null,
      hasOlder,
      loadingOlder: false,
      loadOlder,
      retry: vi.fn(),
    }));
    setSession({ sessionStatus: "running" });
    const view = renderPanel();

    fireEvent.click(screen.getByTestId("tasks-view-toggle"));
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
    await waitFor(() => expect(loadOlder).toHaveBeenCalledTimes(1));
    view.rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");

    entries = [
      ...entries,
      journalEntry(15, { kind: "plan_status", content: { status: "started" } }),
      status(16, "step-0", "started"),
      status(17, "step-1", "queued"),
    ];
    view.rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");
  });

  it("resets status-only All view when an appended cleared plan starts a boundary", async () => {
    const currentEntries: JournalEntry[] = [
      status(10, "step-0", "queued"),
      status(11, "step-1", "queued"),
    ];
    const entries = currentEntries;
    const loadOlder = vi.fn();
    vi.mocked(useSessionJournal).mockImplementation(() => ({
      entries,
      isLoading: false,
      error: null,
      hasOlder: false,
      loadingOlder: false,
      loadOlder,
      retry: vi.fn(),
    }));
    setSession({ sessionStatus: "running" });
    const view = renderPanel();

    fireEvent.click(screen.getByTestId("tasks-view-toggle"));
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
    entries.push(
      journalEntry(15, {
        kind: "plan",
        content: { name: "", version: 2, source: "agent", steps: [], cleared: true },
      }),
      status(16, "step-0", "queued"),
      status(17, "step-1", "queued"),
    );
    view.rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");
  });

  it("keeps All view when an older boundary prepend arrives with an unrelated append", async () => {
    const currentEntries: JournalEntry[] = [
      journalPlan(10, ["step-0"], ["step-1"]),
      status(12, "step-0", "queued"),
    ];
    const entries = [...currentEntries];
    const loadOlder = vi.fn();
    vi.mocked(useSessionJournal).mockImplementation(() => ({
      entries,
      isLoading: false,
      error: null,
      hasOlder: false,
      loadingOlder: false,
      loadOlder,
      retry: vi.fn(),
    }));
    setSession({ sessionStatus: "running" });
    const view = renderPanel();

    fireEvent.click(screen.getByTestId("tasks-view-toggle"));
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
    entries.push(
      journalEntry(20, { kind: "note", content: { body: "Live update" } }),
      journalEntry(4, { kind: "plan_status", content: { status: "started" } }),
    );
    // Keep positions ordered as a real journal page merge would.
    entries.sort((left, right) => left.position - right.position);
    view.rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
  });
});

describe("48-hour grouped completed window", () => {
  const HOUR_S = 3600;
  const WINDOW_S = 48 * HOUR_S;
  const NOW_S = 1_800_000_000;

  it("hides completed tasks strictly older than 48h while keeping tasks at exactly 48h", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW_S * 1000);
    try {
      const steps: [string][] = Array.from({ length: 9 }, (_, index) => [`task-${index}`]);
      showJournal([
        journalPlan(0, ...steps),
        journalEntry(1, {
          kind: "status",
          step: "task-0",
          created_at: NOW_S - WINDOW_S - 1,
          content: { status: "done", text: "Expired" },
        }),
        journalEntry(2, {
          kind: "status",
          step: "task-1",
          created_at: NOW_S - WINDOW_S,
          content: { status: "done", text: "Exact boundary" },
        }),
      ]);
      setSession({ sessionStatus: "idle" });
      renderPanel();

      expect(screen.getByTestId("tasks-completed-toggle")).toHaveTextContent("Show completed (1)");
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "1 completed >48h hidden",
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps unknown, native, carried, reopened, redone, and ignores post-done edits and replans across size bands", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW_S * 1000);
    try {
      // <=8 inline band: hides strictly >48h, keeps unknown (0), carried, reopened, redone, and respects original done over edit/replan.
      const inlineEntries: JournalEntry[] = [
        journalPlan(
          0,
          ["old"],
          ["edited"],
          ["unknown"],
          ["carried"],
          ["reopened"],
          ["redone"],
          ["active"],
        ),
        journalEntry(1, {
          kind: "status",
          step: "old",
          created_at: NOW_S - WINDOW_S - 10,
          content: { status: "done", text: "Old" },
        }),
        journalEntry(2, {
          kind: "status",
          step: "edited",
          created_at: NOW_S - WINDOW_S - 10,
          content: { status: "done", text: "Orig" },
        }),
        journalEntry(3, {
          kind: "status",
          step: "edited",
          created_at: NOW_S - 10,
          content: { status: "done", text: "Edited" },
        }),
        journalEntry(4, {
          kind: "status",
          step: "unknown",
          created_at: 0,
          content: { status: "done", text: "No stamp" },
        }),
        journalEntry(5, {
          kind: "status",
          step: "carried",
          created_at: NOW_S - WINDOW_S - 10,
          content: {
            status: "done",
            text: "Copied",
            carried_from: { session_id: "old", wait_id: "w1" },
          },
        }),
        journalEntry(6, {
          kind: "status",
          step: "reopened",
          created_at: NOW_S - WINDOW_S - 10,
          content: { status: "done", text: "Old" },
        }),
        journalEntry(7, {
          kind: "status",
          step: "reopened",
          created_at: NOW_S - 10,
          content: { status: "started", text: "Reopen" },
        }),
        journalEntry(8, {
          kind: "status",
          step: "redone",
          created_at: NOW_S - WINDOW_S - 10,
          content: { status: "done", text: "Old" },
        }),
        journalEntry(9, {
          kind: "status",
          step: "redone",
          created_at: NOW_S - 100,
          content: { status: "started", text: "Redo" },
        }),
        journalEntry(10, {
          kind: "status",
          step: "redone",
          created_at: NOW_S - 50,
          content: { status: "done", text: "Redone" },
        }),
        journalEntry(11, {
          kind: "plan",
          created_at: NOW_S - 5,
          content: {
            name: "Replan",
            version: 2,
            source: "agent",
            steps: ["old", "edited", "unknown", "carried", "reopened", "redone", "active"].map(
              (id) => ({ id, name: id, goal: null, depends_on: [] }),
            ),
          },
        }),
      ];
      showJournal(inlineEntries);
      setSession({ sessionStatus: "running" });
      const { rerender } = renderPanel();

      const ids = () => screen.getAllByTestId("tasks-row").map((el) => el.dataset.stepId);
      expect(ids()).toEqual(["unknown", "carried", "reopened", "redone", "active"]);
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "2 completed >48h hidden",
      );

      // Status-only (no plan) uses inline fold and still hides strictly >48h.
      showJournal([
        journalEntry(1, {
          kind: "status",
          step: "s-old",
          created_at: NOW_S - WINDOW_S - 5,
          content: { status: "done", text: "Old" },
        }),
        journalEntry(2, {
          kind: "status",
          step: "s-new",
          created_at: NOW_S - 30,
          content: { status: "done", text: "New" },
        }),
      ]);
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(ids()).toEqual(["s-new"]);
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "1 completed >48h hidden",
      );

      // Native completed tasks have no completion timestamps and remain visible.
      showJournal([]);
      setSession({
        sessionStatus: "idle",
        todos: [
          { content: "Native done", status: "completed", activeForm: "" },
          { content: "Native open", status: "pending", activeForm: "" },
        ],
      });
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(ids()).toEqual(["task-1", "task-2"]);
      expect(screen.queryByTestId("tasks-completed-window-note")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows truthful counts in 44-task, >50-task, and all-older-than-48h plans without hiding Show all", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW_S * 1000);
    try {
      // 44-task shape: 7 running, 23 queued, 14 completed (10 >48h hidden, 4 visible).
      const steps44: [string][] = [];
      for (let i = 0; i < 7; i += 1) steps44.push([`active-${i}`]);
      for (let i = 0; i < 14; i += 1) steps44.push([`done-${i}`]);
      for (let i = 0; i < 23; i += 1) steps44.push([`queued-${i}`]);
      const entries44: JournalEntry[] = [journalPlan(0, ...steps44)];
      let pos = 1;
      for (let i = 0; i < 7; i += 1) {
        entries44.push(
          journalEntry(pos++, {
            kind: "status",
            step: `active-${i}`,
            created_at: NOW_S - 60,
            content: { status: "started", text: "Run" },
          }),
        );
      }
      for (let i = 0; i < 23; i += 1) {
        entries44.push(
          journalEntry(pos++, {
            kind: "status",
            step: `queued-${i}`,
            created_at: NOW_S - 60,
            content: { status: "queued", text: "Queued" },
          }),
        );
      }
      for (let i = 0; i < 14; i += 1) {
        entries44.push(
          journalEntry(pos++, {
            kind: "status",
            step: `done-${i}`,
            created_at: i < 10 ? NOW_S - WINDOW_S - 60 : NOW_S - 60,
            content: { status: "done", text: "Done" },
          }),
        );
      }
      showJournal(entries44);
      setSession({ sessionStatus: "running" });
      const { rerender } = renderPanel();

      expect(screen.getByTestId("tasks-summary")).toHaveTextContent("14 / 44 completed");
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "10 completed >48h hidden",
      );
      const toggle44 = screen.getByTestId("tasks-completed-toggle");
      expect(toggle44).toHaveTextContent("Show completed (4)");
      fireEvent.click(toggle44);
      expect(toggle44).toHaveTextContent("Hide completed (4)");
      expect(screen.getAllByTestId("tasks-row")).toHaveLength(11);

      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.queryByTestId("tasks-completed-window-note")).toBeNull();
      expect(screen.getAllByTestId("tasks-row")).toHaveLength(44);

      // >50-task shape keeps Unfinished N + >48h note + visible Completed (N) in grouped view.
      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      const steps52: [string][] = Array.from({ length: 52 }, (_, i) => [`s-${i}`]);
      showJournal([
        journalPlan(0, ...steps52),
        journalEntry(1, {
          kind: "status",
          step: "s-0",
          created_at: NOW_S - WINDOW_S - 1,
          content: { status: "done", text: "Old" },
        }),
        journalEntry(2, {
          kind: "status",
          step: "s-1",
          created_at: NOW_S - WINDOW_S - 1,
          content: { status: "done", text: "Old" },
        }),
        journalEntry(3, {
          kind: "status",
          step: "s-2",
          created_at: NOW_S - 10,
          content: { status: "done", text: "Recent" },
        }),
      ]);
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.getByTestId("tasks-summary")).toHaveTextContent("Unfinished 49");
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "2 completed >48h hidden",
      );
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveTextContent("Completed (1)");

      // Single-task plan strictly older than 48h shows grouped-older-only and keeps Show all reachable.
      showJournal([
        journalPlan(0, ["solo"]),
        journalEntry(1, {
          kind: "status",
          step: "solo",
          created_at: NOW_S - WINDOW_S - 10,
          content: { status: "done", text: "Old" },
        }),
      ]);
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.queryByText("No tasks yet")).toBeNull();
      expect(screen.getByTestId("tasks-grouped-older-only")).toHaveTextContent(
        "The completed task is older than 48h.",
      );
      expect(screen.getByTestId("tasks-view-toggle")).toBeVisible();
      fireEvent.click(screen.getByTestId("tasks-grouped-show-all"));
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      expect(screen.getAllByTestId("tasks-row").map((el) => el.dataset.stepId)).toEqual(["solo"]);

      // Multi-task plan where all completed tasks are older than 48h (switch back from All view first).
      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      showJournal([
        journalPlan(0, ["a"], ["b"]),
        journalEntry(1, {
          kind: "status",
          step: "a",
          created_at: NOW_S - WINDOW_S - 10,
          content: { status: "done", text: "Old" },
        }),
        journalEntry(2, {
          kind: "status",
          step: "b",
          created_at: NOW_S - WINDOW_S - 5,
          content: { status: "done", text: "Old" },
        }),
      ]);
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.getByTestId("tasks-grouped-older-only")).toHaveTextContent(
        "All 2 completed tasks are older than 48h.",
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps full dependency readiness and graph data when an upstream done step is hidden", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW_S * 1000);
    try {
      showJournal([
        journalPlan(0, ["done-old"], ["downstream", ["done-old"]]),
        journalEntry(1, {
          kind: "status",
          step: "done-old",
          created_at: NOW_S - WINDOW_S - 10,
          content: { status: "done", text: "Old" },
        }),
      ]);
      renderPanel();
      const rows = screen.getAllByTestId("tasks-row");
      expect(rows.map((el) => [el.dataset.stepId, el.dataset.state])).toEqual([
        ["downstream", "ready"],
      ]);
      expect(rows[0]).toHaveTextContent("Ready to start");
      expect(rows[0]?.textContent).not.toContain("Waiting for");

      fireEvent.click(screen.getByTestId("tasks-plan-graph"));
      return waitFor(() => {
        const graph = screen.getByTestId("workflow-graph-overlay");
        expect(graph).toHaveAttribute("data-steps", "done-old< downstream<done-old");
        expect(graph).toHaveTextContent("done-old:done downstream:ready");
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("ages open grouped rows with bounded next-expiry timers, wake listeners, and active reopen refresh", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW_S * 1000);
    const setTimeoutSpy = vi.spyOn(window, "setTimeout");
    try {
      const steps: [string][] = Array.from({ length: 9 }, (_, i) => [`t-${i}`]);
      showJournal([
        journalPlan(0, ...steps),
        // t-0 is at exact 48h -> expires in 1ms.
        journalEntry(1, {
          kind: "status",
          step: "t-0",
          created_at: NOW_S - WINDOW_S,
          content: { status: "done", text: "Boundary" },
        }),
        // t-1 expires in 2h + 1ms.
        journalEntry(2, {
          kind: "status",
          step: "t-1",
          created_at: NOW_S - WINDOW_S + 2 * HOUR_S,
          content: { status: "done", text: "Later" },
        }),
        // t-2 expires in 40h + 1ms (>24h cap -> bounded at 24h).
        journalEntry(3, {
          kind: "status",
          step: "t-2",
          created_at: NOW_S - 8 * HOUR_S,
          content: { status: "done", text: "Far" },
        }),
      ]);
      const { rerender } = renderPanel();
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveTextContent("Show completed (3)");
      expect(screen.queryByTestId("tasks-completed-window-note")).toBeNull();
      // First armed expiry delay is 1ms (not a 30s poll).
      expect(setTimeoutSpy.mock.calls.some(([, delay]) => delay === 1)).toBe(true);
      expect(setTimeoutSpy.mock.calls.some(([, delay]) => delay === 30_000)).toBe(false);

      act(() => {
        vi.advanceTimersByTime(1);
      });
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveTextContent("Show completed (2)");
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "1 completed >48h hidden",
      );
      expect(setTimeoutSpy.mock.calls.some(([, delay]) => delay === 2 * HOUR_S * 1000)).toBe(true);

      // Wake before next expiry leaves counts unchanged.
      act(() => {
        vi.setSystemTime(NOW_S * 1000 + HOUR_S * 1000);
        window.dispatchEvent(new Event("focus"));
      });
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveTextContent("Show completed (2)");

      // Wake after t-1 expiry via visibilitychange refreshes immediately.
      act(() => {
        vi.setSystemTime(NOW_S * 1000 + 2 * HOUR_S * 1000 + 10);
        Object.defineProperty(document, "visibilityState", {
          value: "visible",
          configurable: true,
        });
        document.dispatchEvent(new Event("visibilitychange"));
      });
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveTextContent("Show completed (1)");
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "2 completed >48h hidden",
      );
      // t-2 is ~38h away, so the single timeout is capped at 24h.
      expect(setTimeoutSpy.mock.calls.some(([, delay]) => delay === 24 * HOUR_S * 1000)).toBe(true);

      // Deactivate, advance past t-2 expiry, and reactivate -> refreshes on reopen.
      rerender(
        <>
          <TasksPanel conversationId="conv" active={false} />
          <SearchProbe />
        </>,
      );
      act(() => {
        vi.setSystemTime(NOW_S * 1000 + 41 * HOUR_S * 1000);
      });
      rerender(
        <>
          <TasksPanel conversationId="conv" active />
          <SearchProbe />
        </>,
      );
      expect(screen.queryByTestId("tasks-completed-toggle")).toBeNull();
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "3 completed >48h hidden",
      );

      // No further expiry timer is armed once no visible known-time completed rows remain.
      const callsBefore = setTimeoutSpy.mock.calls.length;
      act(() => {
        vi.advanceTimersByTime(60_000);
      });
      expect(setTimeoutSpy.mock.calls.length).toBe(callsBefore);
    } finally {
      setTimeoutSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("navigates to a hidden >48h task via progress strip or taskToShow by opening All view without mutating saved folds", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW_S * 1000);
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      const steps: [string][] = Array.from({ length: 9 }, (_, i) => [`step-${i}`]);
      showJournal([
        journalPlan(0, ...steps),
        journalEntry(1, {
          kind: "status",
          step: "step-0",
          created_at: NOW_S - WINDOW_S - 10,
          content: { status: "done", text: "Old" },
        }),
        journalEntry(2, {
          kind: "status",
          step: "step-1",
          created_at: NOW_S - 10,
          content: { status: "queued", text: "Hold" },
        }),
      ]);
      renderPanel();

      expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "false");
      fireEvent.click(screen.getAllByTestId("tasks-progress-segment")[0]!);
      act(() => {
        vi.advanceTimersByTime(50);
      });
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      const firstRow = screen
        .getAllByTestId("tasks-row")
        .find((el) => el.dataset.stepId === "step-0");
      expect(firstRow).toHaveAttribute("data-flash", "true");

      fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");
      expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "false");

      // Direct taskToShow (e.g. chat marker click) also reveals the hidden >48h row in All view.
      act(() => {
        useSessionTasksActions.setState({
          taskToShow: { conversationId: "conv", stepId: "step-0" },
        });
      });
      act(() => {
        vi.advanceTimersByTime(50);
      });
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      const secondRow = screen
        .getAllByTestId("tasks-row")
        .find((el) => el.dataset.stepId === "step-0");
      expect(secondRow).toHaveAttribute("data-flash", "true");
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
      vi.useRealTimers();
    }
  });

  it("stays conservative across unloaded pagination gaps and hides once All view loads contiguous history", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW_S * 1000);
    try {
      const steps: [string][] = [
        ["old-single"],
        ["gapped-edited"],
        ...Array.from({ length: 7 }, (_, i): [string] => [`open-${i}`]),
      ];
      const basePlan = journalPlan(0, ...steps);
      const oldSingle = journalEntry(10, {
        kind: "status",
        step: "old-single",
        created_at: NOW_S - WINDOW_S - 600,
        content: { status: "done", text: "Old single" },
      });
      const gappedOriginal = journalEntry(11, {
        kind: "status",
        step: "gapped-edited",
        created_at: NOW_S - WINDOW_S - 600,
        content: { status: "done", text: "Original done" },
      });
      const gappedEdit = journalEntry(110, {
        kind: "status",
        step: "gapped-edited",
        created_at: NOW_S - 60,
        content: { status: "done", text: "Edited done" },
      });
      const filler: JournalEntry[] = [];
      for (let pos = 1; pos < 10; pos += 1) {
        filler.push(journalEntry(pos, { content: { body: `note ${pos}` } }));
      }
      for (let pos = 12; pos < 110; pos += 1) {
        filler.push(journalEntry(pos, { content: { body: `note ${pos}` } }));
      }
      const gappedEntries = [basePlan, oldSingle, gappedOriginal, gappedEdit];
      const contiguousEntries = [
        basePlan,
        ...filler.slice(0, 9),
        oldSingle,
        gappedOriginal,
        ...filler.slice(9),
        gappedEdit,
      ];

      let loadedAll = false;
      let rerenderRef: ((ui: React.ReactElement) => void) | null = null;
      const loadOlder = vi.fn(() => {
        loadedAll = true;
        rerenderRef?.(
          <>
            <TasksPanel conversationId="conv" active />
            <SearchProbe />
          </>,
        );
      });
      vi.mocked(useSessionJournal).mockImplementation(() => ({
        entries: loadedAll ? contiguousEntries : gappedEntries,
        isLoading: false,
        error: null,
        hasOlder: !loadedAll,
        loadingOlder: false,
        loadOlder,
        retry: vi.fn(),
      }));
      setSession({ sessionStatus: "idle" });
      const view = renderPanel();
      rerenderRef = view.rerender;

      // Unloaded gap prevents walking back from pos 110 to pos 11, so gapped-edited stays visible.
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "1 completed >48h hidden",
      );
      expect(screen.getByTestId("tasks-completed-toggle")).toHaveTextContent("Show completed (1)");

      // Opening All view loads the gap contiguously and shows every task.
      act(() => {
        fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      });
      expect(loadOlder).toHaveBeenCalledTimes(1);
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
      expect(screen.getAllByTestId("tasks-row")).toHaveLength(9);

      // Returning to grouped view with contiguous history resolves pos 11 (>48h) for gapped-edited too.
      act(() => {
        fireEvent.click(screen.getByTestId("tasks-view-toggle"));
      });
      expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "grouped");
      expect(screen.getByTestId("tasks-completed-window-note")).toHaveTextContent(
        "2 completed >48h hidden",
      );
      expect(screen.queryByTestId("tasks-completed-toggle")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("preserves grouped Queued expansion and All view folds when a non-cleared plan v2 revision is appended", () => {
    const fortyNineSteps: [string][] = Array.from({ length: 49 }, (_, index) => [`s-${index}`]);
    const fiftySteps: [string][] = Array.from({ length: 50 }, (_, index) => [`s-${index}`]);
    const fiftyOneSteps: [string][] = Array.from({ length: 51 }, (_, index) => [`s-${index}`]);
    const baseEntries: JournalEntry[] = [
      journalPlan(0, ...fortyNineSteps),
      status(1, "s-0", "done"),
      status(2, "s-1", "queued"),
    ];
    showJournal(baseEntries);
    setSession({ sessionStatus: "running" });
    const { rerender } = renderPanel();

    fireEvent.click(screen.getByTestId("tasks-queued-toggle"));
    fireEvent.click(screen.getByTestId("tasks-completed-toggle"));
    expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute("aria-expanded", "true");

    // Non-cleared replan within the same size band (49 -> 50) keeps both groups expanded.
    const revisedPlanV2 = journalEntry(3, {
      id: "plan-v2",
      kind: "plan",
      content: {
        name: "The plan",
        version: 2,
        source: "agent",
        steps: fiftySteps.map(([id]) => ({ id, name: id, goal: null, depends_on: [] })),
      },
    });
    showJournal([...baseEntries, revisedPlanV2]);
    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute("aria-expanded", "true");

    // Non-cleared replan crossing into >50 (50 -> 51) in grouped view keeps Queued expanded
    // while intentionally resetting Completed for the new size band.
    const revisedPlanV3 = journalEntry(4, {
      id: "plan-v3",
      kind: "plan",
      content: {
        name: "The plan",
        version: 3,
        source: "agent",
        steps: fiftyOneSteps.map(([id]) => ({ id, name: id, goal: null, depends_on: [] })),
      },
    });
    showJournal([...baseEntries, revisedPlanV2, revisedPlanV3]);
    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByTestId("tasks-summary")).toHaveTextContent("Unfinished 50");
    expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute("aria-expanded", "false");

    // In All view, appending another non-cleared replan revision preserves All view and saved folds.
    fireEvent.click(screen.getByTestId("tasks-completed-toggle"));
    expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(screen.getByTestId("tasks-view-toggle"));
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
    const revisedPlanV4 = journalEntry(5, {
      id: "plan-v4",
      kind: "plan",
      content: {
        name: "The plan",
        version: 4,
        source: "agent",
        steps: [
          ...fiftyOneSteps.map(([id]) => ({ id, name: id, goal: null, depends_on: [] })),
          { id: "s-51", name: "s-51", goal: null, depends_on: [] },
        ],
      },
    });
    showJournal([...baseEntries, revisedPlanV2, revisedPlanV3, revisedPlanV4]);
    rerender(
      <>
        <TasksPanel conversationId="conv" active />
        <SearchProbe />
      </>,
    );
    expect(screen.getByLabelText("Tasks")).toHaveAttribute("data-view", "all");
    fireEvent.click(screen.getByTestId("tasks-view-toggle"));
    expect(screen.getByTestId("tasks-queued-toggle")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("tasks-completed-toggle")).toHaveAttribute("aria-expanded", "true");
  });
});

it("keeps the grouped completion clock through relinks and all-view stable step order", async () => {
  const now = Math.floor(Date.now() / 1000);
  const plan = journalPlan(0, ["active"], ["finished"]);
  plan.content.lineage_id = "lineage";
  const block = {
    block_id: "group",
    title: "Release notes",
    kind: "delivery" as const,
    steps: ["active", "finished"],
  };
  plan.content.work_blocks_v1 = [block];
  const start = status(1, "finished", "started");
  start.created_at = now - 51 * 3600;
  const done = status(2, "finished", "done");
  done.created_at = now - 49 * 3600;
  const active = status(3, "active", "started");
  active.created_at = now - 2 * 3600;
  const relink = status(4, "finished", "done");
  relink.created_at = now - 3600;
  relink.content.work_completed_at = done.created_at;
  const read = vi.spyOn(workBlocks, "fetchWorkBlocks").mockResolvedValue({
    server_time: now,
    lineage_id: "lineage",
    revision: plan.id,
    ungrouped: [],
    items: [
      {
        ...block,
        done: 1,
        total: 2,
        state: "running",
        outcome: "Publish",
        project_id: "Example",
        series_id: "Docs",
        task_refs: [],
        step_details: [active, relink].map((row) => ({
          id: row.step!,
          name: row.step!,
          waiting_on: [],
          status: String(row.content.status),
          status_id: row.id,
          updated_at: row.created_at,
        })),
      },
    ],
  });
  onTestFinished(() => {
    read.mockRestore();
  });
  setSession({ sessionStatus: "running" });
  showJournal([plan, start, done, active, relink]);
  const ui = renderPanel();
  const ids = () =>
    Array.from(ui.container.querySelectorAll("[data-step-id]"), (node) =>
      node.getAttribute("data-step-id"),
    );
  await screen.findByText("Show all · 1 older");
  expect(ids()).toEqual(["active"]);
  expect(screen.queryByTestId("tasks-completed-window-note")).toBeNull();
  fireEvent.click(screen.getByText("Show all · 1 older"));
  expect(ids()).toEqual(["active", "finished"]);
  expect(screen.queryByTestId("tasks-completed-window-note")).toBeNull();
  fireEvent.click(screen.getByTestId("tasks-view-toggle"));
  expect(ids()).toEqual(["finished", "active"]);
  expect(ui.container.querySelector('[aria-label="Work groups"]')).toBeNull();
  fireEvent.click(screen.getByTestId("tasks-view-toggle"));
  expect(screen.getByText("Last 48 hours")).toBeVisible();
  expect(ids()).toEqual(["active", "finished"]);
  expect(read).toHaveBeenCalledTimes(1);

  // The language pack translates the region label independently of the jump handler.
  screen.getByRole("region", { name: "Work groups" }).setAttribute("aria-label", "任务分组");
  Element.prototype.scrollIntoView = vi.fn();
  try {
    act(() => openTasksTab("conv", "active"));
    await waitFor(() =>
      expect(ui.container.querySelector('[data-step-id="active"]')).toHaveFocus(),
    );
  } finally {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  }
});
