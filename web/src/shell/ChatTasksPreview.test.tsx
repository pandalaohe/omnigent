import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { SessionTasksView } from "@/hooks/useSessionTasks";
import { nativeTaskProgress, planSteps, stepProgress, type NativeTask } from "@/lib/sessionJournal";
import { journalEntry, journalPlan } from "@/test/journalFixtures";
import { useSessionTasksActions } from "@/store/sessionTasksActions";
import { ChatTasksPreview } from "./ChatTasksPreview";

function view(todos: NativeTask[], extra: Partial<SessionTasksView> = {}): SessionTasksView {
  return {
    plan: null,
    progress: nativeTaskProgress(todos, true),
    native: true,
    journal: { entries: extra.plan ? [extra.plan] : [] } as SessionTasksView["journal"],
    journalSupported: true,
    loading: false,
    sessionWorking: true,
    paused: null,
    ...extra,
  };
}

const TODOS: NativeTask[] = [
  { content: "Add the flag", status: "completed", activeForm: "Adding the flag" },
  { content: "Document it", status: "in_progress", activeForm: "Documenting it" },
  { content: "Run the tests", status: "pending", activeForm: "Running the tests" },
];

afterEach(() => {
  cleanup();
  useSessionTasksActions.setState({ tasksTabToOpen: null });
});

describe("ChatTasksPreview", () => {
  it("takes no space while there are no tasks, or while it's unknown whether there's a plan", () => {
    // It returns null rather than an empty bar, so the chat keeps its height.
    const { container, rerender } = render(
      <ChatTasksPreview conversationId="c" tasks={view([])} />,
    );
    expect(container.firstChild).toBeNull();
    rerender(<ChatTasksPreview conversationId="c" tasks={view(TODOS, { loading: true })} />);
    expect(container.firstChild).toBeNull();
  });

  it("previews the count and the task in progress, and opens the Tasks tab on click", () => {
    render(<ChatTasksPreview conversationId="c" tasks={view(TODOS)} />);
    const preview = screen.getByTestId("tasks-preview");
    expect(preview.textContent).toBe("Tasks1/3·Documenting it");
    expect(preview.getAttribute("aria-label")).toBe(
      "Tasks, 1 of 3 finished: Documenting it. Open the Tasks tab",
    );
    fireEvent.click(preview);
    expect(useSessionTasksActions.getState().tasksTabToOpen).toBe("c");
  });

  it("shows only the unfinished count for long plans, including failed steps", () => {
    const steps = Array.from({ length: 60 }, (_, i): [string] => [`check-${i}`]);
    const plan = journalPlan(0, ...steps);
    const statuses = steps.map(([step], index) =>
      journalEntry(index + 1, {
        kind: "status",
        step,
        content: { status: index === 0 ? "failed" : "done" },
      }),
    );
    const tasks = () =>
      view([], { plan, native: false, progress: stepProgress(planSteps(plan), statuses, false) });
    const { rerender } = render(<ChatTasksPreview conversationId="c" tasks={tasks()} />);
    expect(screen.getByTestId("tasks-preview")).toHaveTextContent("TasksUnfinished 1");
    expect(screen.getByTestId("tasks-preview")).not.toHaveTextContent("60");
    statuses[0]!.content.status = "done";
    rerender(<ChatTasksPreview conversationId="c" tasks={tasks()} />);
    expect(screen.getByTestId("tasks-preview")).toHaveAccessibleName("Unfinished 0");
  });

  it("counts a failed task as finished, and says one failed", () => {
    const plan = journalPlan(0, ["measure"], ["pool"]);
    const statuses = [
      journalEntry(1, { kind: "status", step: "measure", content: { status: "done", text: "" } }),
      journalEntry(2, { kind: "status", step: "pool", content: { status: "failed", text: "" } }),
    ];
    const progress = stepProgress(planSteps(plan), statuses, false);
    render(
      <ChatTasksPreview
        conversationId="c"
        tasks={view([], { plan, progress, native: false, sessionWorking: false })}
      />,
    );
    expect(screen.getByTestId("tasks-preview").textContent).toBe("Tasks2/2·Finished, 1 failed");
  });

  it("leads with a task waiting for you, in pink", () => {
    const plan = journalPlan(0, ["build"], ["approve", ["build"]]);
    const statuses = [
      journalEntry(1, { kind: "status", step: "build", content: { status: "done", text: "ok" } }),
      journalEntry(2, {
        kind: "status",
        step: "approve",
        content: { status: "needs_input", text: "Approve the deploy?" },
      }),
    ];
    const progress = stepProgress(planSteps(plan), statuses, true);
    render(
      <ChatTasksPreview conversationId="c" tasks={view([], { plan, progress, native: false })} />,
    );
    const preview = screen.getByTestId("tasks-preview");
    expect(preview.textContent).toBe("Tasks1/2·Waiting for you: approve");
    expect(within(preview).getByText("Waiting for you")).toHaveClass("text-brand-accent");
  });

  it("names the plan in its label and, on hover or focus, its tooltip", async () => {
    const plan = journalPlan(0, ["measure"]);
    plan.content.name = "Cut GET /orders p95 by 20%";
    const progress = stepProgress(planSteps(plan), [], true);
    render(
      <ChatTasksPreview conversationId="c" tasks={view([], { plan, progress, native: false })} />,
    );
    const preview = screen.getByTestId("tasks-preview");
    expect(preview.getAttribute("aria-label")).toBe(
      "Tasks for Cut GET /orders p95 by 20%, 0 of 1 finished: Next: measure. Open the Tasks tab",
    );
    fireEvent.focus(preview);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Cut GET /orders p95 by 20%");
  });

  it("keeps the native-shell stylesheet hook on the layout row", () => {
    // index.css moves `.chat-tasks-preview` below the safe-area-shifted header
    // in the iOS and Android shells; without the hook the header covers it.
    const { container } = render(<ChatTasksPreview conversationId="c" tasks={view(TODOS)} />);
    expect(container.firstElementChild).toHaveClass("chat-tasks-preview");
  });

  it("shows the lead state's semantic glyph and Paused label when idle", () => {
    const plan = journalPlan(0, ["deploy"]);
    const statuses = [
      journalEntry(1, { kind: "status", step: "deploy", content: { status: "started", text: "" } }),
    ];
    const progress = stepProgress(planSteps(plan), statuses, false);
    render(
      <ChatTasksPreview
        conversationId="c"
        tasks={view([], {
          plan,
          progress,
          native: false,
          sessionWorking: false,
          paused: "Paused",
        })}
      />,
    );
    const preview = screen.getByTestId("tasks-preview");
    expect(preview.textContent).toBe("Tasks0/1·Paused: deploy");
    expect(preview.querySelector("svg.lucide-circle-pause")).not.toBeNull();
  });

  it("shows Queued with Clock glyph when a queued step leads", () => {
    const plan = journalPlan(0, ["hold"]);
    const statuses = [
      journalEntry(1, {
        kind: "status",
        step: "hold",
        content: { status: "queued", text: "Wait for child slot" },
      }),
    ];
    const progress = stepProgress(planSteps(plan), statuses, false);
    render(
      <ChatTasksPreview
        conversationId="c"
        tasks={view([], {
          plan,
          progress,
          native: false,
          sessionWorking: false,
          paused: null,
        })}
      />,
    );
    const preview = screen.getByTestId("tasks-preview");
    expect(preview.textContent).toBe("Tasks0/1·Queued: hold");
    expect(preview.querySelector("svg.lucide-clock")).not.toBeNull();
  });

  it("shows derived mother-plan states and never displays Ready to start or Paused", () => {
    const plan = journalPlan(0, ["build"], ["review"], ["bare"]);
    const entries = [
      journalEntry(1, {
        kind: "dispatch",
        step: "build",
        author: { type: "omnigent" },
        content: { session_id: "c-run" },
      }),
      journalEntry(2, {
        kind: "dispatch",
        step: "review",
        author: { type: "omnigent" },
        content: { session_id: "c-wait" },
      }),
    ];
    const progress = stepProgress(planSteps(plan), entries, false, false, {
      motherPlan: true,
      selfWorking: false,
      linkedSessions: new Map([
        ["c-run", { id: "c-run", title: "worker:build", busy: true }],
        [
          "c-wait",
          { id: "c-wait", title: "worker:review", busy: true, pending_elicitations_count: 1 },
        ],
      ]),
    });
    render(
      <ChatTasksPreview
        conversationId="c"
        tasks={view([], {
          plan,
          progress,
          native: false,
          motherPlan: true,
          sessionWorking: false,
          paused: null,
        })}
      />,
    );
    const preview = screen.getByTestId("tasks-preview");
    expect(preview.textContent).toBe("Tasks0/3·Waiting for you: review");
    expect(preview.textContent).not.toContain("Ready");
    expect(preview.textContent).not.toContain("Paused");
  });
});
