import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import type * as Capabilities from "@/lib/CapabilitiesContext";
import type * as WorkBlocks from "@/lib/workBlocks";
import { afterEach, expect, it, vi } from "vitest";
import {
  boardWorkLink,
  fetchWorkBlocks,
  matchesWorkSnapshot,
  type WorkSnapshot,
} from "@/lib/workBlocks";
import { stepProgress, planSteps } from "@/lib/sessionJournal";
import { useSessionTasksActions } from "@/store/sessionTasksActions";
import { journalEntry, journalPlan } from "@/test/journalFixtures";
import { BoardWorkBlocks, WorkBlockList, WorkStepTarget } from "./WorkBlockList";

vi.mock("@/lib/workBlocks", async (original) => ({
  ...(await original<typeof WorkBlocks>()),
  fetchWorkBlocks: vi.fn(),
}));
vi.mock("@/lib/CapabilitiesContext", async (original) => ({
  ...(await original<typeof Capabilities>()),
  useServerInfo: () => ({ session_journal: true, features: { workflows: true } }),
}));

const plan = journalPlan(0, ["build"], ["check"]);
const completed = journalEntry(1, {
  kind: "status",
  step: "build",
  content: { status: "done", text: "Built" },
});
const block = { block_id: "x", title: "Build", kind: "delivery", steps: ["build"] } as const;
plan.content.work_blocks_v1 = [block];
plan.content.lineage_id = "lineage";
const snapshot: WorkSnapshot = {
  ungrouped: [
    {
      id: "check",
      name: "Check",
      status: "pending",
      status_id: null,
      waiting_on: [],
      updated_at: null,
    },
  ],
  lineage_id: "lineage",
  revision: plan.id,
  server_time: completed.created_at + 49 * 3600,
  items: [
    {
      ...block,
      steps: ["build"],
      project_id: "Example",
      series_id: "Tools",
      done: 1,
      total: 1,
      state: "done",
      outcome: "Checked",
      task_refs: [{ source_id: "one", uid: "A01@west", progress: "completed" }],
      step_details: [
        {
          id: "build",
          name: "Build",
          status: "done",
          status_id: completed.id,
          waiting_on: [],
          updated_at: completed.created_at,
        },
      ],
    },
  ],
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useSessionTasksActions.setState({ taskToShow: null, tasksTabToOpen: null });
});

it("requires both the same plan and the same status evidence", () => {
  const rows = stepProgress(planSteps(plan), [completed], false);
  expect(matchesWorkSnapshot(snapshot, plan, rows)).toBe(true);
  expect(matchesWorkSnapshot({ ...snapshot, lineage_id: "another" }, plan, rows)).toBe(false);
  expect(matchesWorkSnapshot(snapshot, plan, stepProgress(planSteps(plan), [], false))).toBe(false);
});

it("opens the addressed group, includes older attempts on request and returns by stable ID", async () => {
  vi.mocked(fetchWorkBlocks).mockResolvedValue(snapshot);
  render(
    <MemoryRouter initialEntries={[boardWorkLink("parent", "lineage", "x")]}>
      <BoardWorkBlocks session="parent" version="1" fallback="Legacy" />
    </MemoryRouter>,
  );
  const header = await screen.findByText("01 · Build · 1/1");
  expect(document.activeElement).toBe(header);
  expect(screen.queryByRole("link", { name: /01-1/ })).toBeNull();
  expect(screen.getByRole("link", { name: /Check/ })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Show all" }));
  const link = screen.getByRole("link", { name: /01-1/ });
  const href = link.getAttribute("href")!;
  expect(href).toContain("workStep=build");
  link.focus();
  fireEvent(window, new Event("online"));
  await screen.findByRole("link", { name: /01-1/ });
  expect(document.activeElement).toBe(link);
  vi.mocked(fetchWorkBlocks).mockRejectedValueOnce(new Error("Offline"));
  fireEvent(window, new Event("online"));
  await screen.findByText("Source unavailable");
  fireEvent(window, new Event("online"));
  expect(await screen.findByText("01 · Build · 1/1")).toBe(document.activeElement);
  render(
    <MemoryRouter initialEntries={[href]}>
      <WorkStepTarget
        session="parent"
        plan={plan}
        progress={stepProgress(planSteps(plan), [completed], false)}
      />
    </MemoryRouter>,
  );
  expect(useSessionTasksActions.getState().taskToShow).toEqual({
    conversationId: "parent",
    stepId: "build",
  });
});

it("shows only groups verified for the exact task pair on the card", async () => {
  vi.mocked(fetchWorkBlocks).mockResolvedValue({
    ...snapshot,
    server_time: completed.created_at,
    items: [
      {
        ...snapshot.items[0],
        block_id: "other",
        title: "Other source",
        task_refs: [{ source_id: "two", uid: "A01@west", progress: "completed" }],
      },
      ...snapshot.items,
    ],
  });
  render(
    <MemoryRouter>
      <BoardWorkBlocks
        session="parent"
        version="1"
        fallback={null}
        task={JSON.stringify(["one", "A01@west"])}
      />
    </MemoryRouter>,
  );
  expect(await screen.findByRole("link", { name: /02-1/ })).toBeTruthy();
  expect(screen.queryByText(/Other source/)).toBeNull();
  expect(screen.queryByRole("link", { name: /Check/ })).toBeNull();
});

it("expands the selected old step and clears links on a failed refresh", async () => {
  vi.mocked(fetchWorkBlocks)
    .mockResolvedValueOnce(snapshot)
    .mockRejectedValue(new Error("Unavailable"));
  render(
    <MemoryRouter>
      <WorkBlockList
        plan={plan}
        session="parent"
        version="1"
        selected="build"
        progress={stepProgress(planSteps(plan), [completed], false)}
        renderRows={(rows, labels) =>
          rows.map((row) => <li key={row.step.id}>{labels?.get(row.step.id)}</li>)
        }
      />
    </MemoryRouter>,
  );
  await screen.findByRole("link", { name: "A01@west" });
  expect(screen.getByText("01-1")).toBeTruthy();
  fireEvent(window, new Event("online"));
  await screen.findByText("Source unavailable");
  expect(screen.queryByRole("link")).toBeNull();
});
