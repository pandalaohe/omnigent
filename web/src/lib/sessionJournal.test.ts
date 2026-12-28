import { describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import { journalEntry, journalPlan as plan } from "@/test/journalFixtures";
import {
  classifyLinkedSession,
  COMPLETED_WINDOW_MS,
  COMPLETED_WINDOW_SECONDS,
  fetchJournalEntryPosition,
  currentPlan,
  failedUpstream,
  finishedTaskCount,
  hasAnyStepLink,
  hasIncompleteCurrentRunHistory,
  isClearedPlan,
  isPlanComplete,
  isRestart,
  latestStatusText,
  mergeJournalEntries,
  nativeTaskProgress,
  partitionCompletedByWindow,
  pausedLabel,
  planGraphRevision,
  planName,
  planSteps,
  planTally,
  planWorkflowId,
  reliableCompletedAtMap,
  resolveStepLinks,
  sessionTaskList,
  sortProgressChronologically,
  stepProgress,
  stepsWithoutPlan,
  stepStatusLabel,
  taskPreviewLead,
  taskPreviewText,
  type JournalEntry,
  type LinkedSessionLive,
  type NativeTask,
} from "./sessionJournal";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

const RUN = "0b6c5f0d8a7e4c3b9a1d2e3f4a5b6c7d";

function status(position: number, step: string, value: string, fields: Partial<JournalEntry> = {}) {
  return journalEntry(position, {
    kind: "status",
    step,
    content: { status: value, text: `${step} ${value}` },
    ...fields,
  });
}

describe("latestStatusText", () => {
  it("is the words of the status written last, whichever step it is on", () => {
    const entries = [
      status(4, "explore", "done", { content: { status: "done", text: "Found it" } }),
      status(9, "fix", "failed", { content: { status: "failed", text: "CI is down" } }),
      status(6, "test", "done", { content: { status: "done", text: "Tests pass" } }),
    ];
    expect(latestStatusText(entries)).toEqual({ status: "failed", text: "CI is down" });
  });

  it("skips a status with no words, such as started, and anything that isn't a status", () => {
    const entries = [
      status(2, "explore", "done", { content: { status: "done", text: " Found it " } }),
      status(5, "fix", "started", { content: { status: "started", text: null } }),
      status(7, "test", "done", { content: { status: "done", text: "  " } }),
      journalEntry(8, { kind: "note", content: { body: "A note" } }),
      status(9, "ship", "done", { content: { status: "paused", text: "Unknown status" } }),
    ];
    expect(latestStatusText(entries)).toEqual({ status: "done", text: "Found it" });
    expect(latestStatusText([entries[1]!, entries[3]!])).toBeNull();
    expect(latestStatusText([])).toBeNull();
  });

  it("counts a started status that has words", () => {
    const entries = [
      status(2, "explore", "done", { content: { status: "done", text: "Found it" } }),
      status(5, "fix", "started", { content: { status: "started", text: "Retrying the build" } }),
    ];
    expect(latestStatusText(entries)).toEqual({ status: "started", text: "Retrying the build" });
  });
});

describe("mergeJournalEntries", () => {
  it("orders by position and keeps one copy of each entry", () => {
    const merged = mergeJournalEntries(
      [journalEntry(2), journalEntry(0)],
      [journalEntry(1), journalEntry(2, { content: { body: "newer copy" } })],
    );
    expect(merged.map((entry) => entry.position)).toEqual([0, 1, 2]);
    expect(merged[2].content.body).toBe("newer copy");
  });
});

describe("stepStatusLabel", () => {
  const now = (1_762_534_860 + 3 * 3600) * 1000;

  it("shows a started step running only while the session works", () => {
    expect(stepStatusLabel("started", 1_762_534_860, true, now)).toBe("In progress");
    expect(stepStatusLabel("started", 1_762_534_860, false, now)).toBe("Started 3h ago");
    expect(stepStatusLabel("started", now / 1000 - 5, false, now)).toBe("Started just now");
  });

  it("labels finished statuses whatever the session does", () => {
    expect(stepStatusLabel("done", 0, true, now)).toBe("Completed");
    expect(stepStatusLabel("failed", 0, false, now)).toBe("Failed");
  });
});

describe("currentPlan", () => {
  it("is the newest plan among the entries", () => {
    expect(currentPlan([plan(0, ["a"]), journalEntry(1), plan(2, ["a"], ["b"])])?.position).toBe(2);
    expect(currentPlan([journalEntry(0)])).toBeNull();
  });
});

describe("planWorkflowId", () => {
  const WORKFLOW = "0123456789abcdef0123456789abcdef";
  const start = { ...plan(0, ["explore"], ["review", ["explore"]]), workflow_id: WORKFLOW };

  it("follows a run's plan through replans that keep one of its steps", () => {
    expect(planWorkflowId([start])).toBe(WORKFLOW);
    // The replan names no workflow, but keeps the exploration step.
    const replan = plan(2, ["explore"], ["review-13730", ["explore"]]);
    expect(planWorkflowId([start, journalEntry(1), replan])).toBe(WORKFLOW);
  });

  it("has none for a plan that shares no step with the run's, or without a run", () => {
    expect(planWorkflowId([start, plan(1, ["triage"], ["fix", ["triage"]])])).toBeNull();
    expect(planWorkflowId([plan(0, ["a"])])).toBeNull();
    expect(planWorkflowId([journalEntry(0)])).toBeNull();
  });

  it("inherits a saved workflow only within the current invocation", () => {
    const boundary = journalEntry(1, {
      kind: "plan_status",
      content: { status: "started" },
    });
    const nextPlan = plan(2, ["explore"]);
    expect(planWorkflowId([start, boundary, nextPlan])).toBeNull();
    const nextStart = { ...nextPlan, workflow_id: WORKFLOW };
    expect(planWorkflowId([start, boundary, nextStart, plan(3, ["explore"])])).toBe(WORKFLOW);
  });
});

describe("stepProgress", () => {
  const steps = planSteps(plan(0, ["a"], ["b"], ["c"], ["d"]));
  const entries = [
    status(1, "a", "started"),
    status(2, "a", "done"),
    status(3, "b", "started"),
    journalEntry(4, { step: "b", content: { body: "first note" } }),
    journalEntry(5, { step: "b", content: { body: "second note" } }),
    status(6, "c", "started"),
    status(7, "c", "failed"),
    status(8, "c", "done"),
  ];

  it("gives each step its newest status and its attempt's start, passing over notes", () => {
    const idle = stepProgress(steps, entries, false);
    // d has no dependencies, so it can start.
    expect(idle.map((item) => item.state)).toEqual(["done", "stopped", "done", "ready"]);
    expect(idle[0].startedAt).toBe(entries[0].created_at);
    // b's notes came after its start, which stays its newest status.
    expect(idle[1].status?.position).toBe(3);
    // c's newest attempt wrote no start (an earlier one failed), so it has no duration.
    expect(idle[2].startedAt).toBeNull();
    expect(idle[3].status).toBeNull();
    expect(stepProgress(steps, entries, true)[1].state).toBe("running");
    const replanned = [...entries, plan(9, ["a"], ["b"], ["c"], ["d"])];
    expect(stepProgress(steps, replanned, false)).toEqual(idle);
    const nextRun = [
      ...replanned,
      journalEntry(10, { kind: "plan_status", content: { status: "started" } }),
      plan(11, ["a"], ["b"], ["c"], ["d"]),
      status(12, "b", "started"),
    ];
    const restarted = stepProgress(steps, nextRun, true);
    expect(restarted.map((item) => item.state)).toEqual(["ready", "running", "ready", "ready"]);
    expect(restarted[1].startedAt).toBe(nextRun.at(-1)!.created_at);
  });

  it.each(["done", "failed"])(
    "times an attempt from its first start, until the step is %s and starts again",
    (ended) => {
      const ci = planSteps(plan(0, ["ci"]));
      const at = (position: number, value: string, seconds: number) =>
        status(position, "ci", value, { created_at: 1_762_534_860 + seconds });
      // The agent restates its start with each push, and starts again after waiting for the user.
      const attempt = [
        at(1, "started", 0),
        at(2, "started", 4_534),
        at(3, "needs_input", 6_000),
        at(4, "started", 6_440),
        at(5, "started", 12_914),
      ];
      expect(stepProgress(ci, attempt, true)[0].startedAt).toBe(attempt[0].created_at);
      const finished = [...attempt, at(6, ended, 14_840)];
      expect(stepProgress(ci, finished, false)[0].startedAt).toBe(attempt[0].created_at);
      const again = [...finished, at(7, "started", 15_000), at(8, "started", 16_000)];
      expect(stepProgress(ci, again, true)[0].startedAt).toBe(again[6].created_at);
    },
  );

  it("marks a start after an earlier one as a restart", () => {
    const first = status(1, "a", "started");
    const failed = status(2, "a", "failed");
    expect(isRestart(first, [])).toBe(false);
    expect(isRestart(failed, [first])).toBe(false);
    expect(isRestart(status(3, "a", "started"), [first, failed])).toBe(true);
    expect(isRestart(status(4, "b", "started"), [first, failed])).toBe(false);
    // Starting again after waiting for the user, a queued pause, or a stop resumes the attempt.
    expect(isRestart(status(3, "a", "started"), [first, status(2, "a", "needs_input")])).toBe(
      false,
    );
    expect(isRestart(status(3, "a", "started"), [first, status(2, "a", "queued")])).toBe(false);
    expect(isRestart(status(3, "a", "started"), [first])).toBe(false);
    expect(isRestart(status(3, "a", "started"), [first, status(2, "a", "done")])).toBe(true);
    // Retrying through a queued step after done or failed is still a restart.
    expect(isRestart(status(4, "a", "started"), [first, failed, status(3, "a", "queued")])).toBe(
      true,
    );
    expect(
      isRestart(status(4, "a", "started"), [
        first,
        status(2, "a", "done"),
        status(3, "a", "queued"),
      ]),
    ).toBe(true);
  });

  it("waits for the user on needs_input, or while a prompt waits on a running task", () => {
    const chain = planSteps(plan(0, ["approve"], ["ship", ["approve"]]));
    const asked = stepProgress(chain, [status(1, "approve", "needs_input")], true);
    // Waiting isn't finished, and what depends on it keeps waiting.
    expect(asked.map((item) => item.state)).toEqual(["needs_input", "waiting"]);
    expect(finishedTaskCount(asked)).toBe(0);
    const started = [status(1, "approve", "started")];
    expect(stepProgress(chain, started, true)[0].state).toBe("running");
    expect(stepProgress(chain, started, true, true)[0].state).toBe("needs_input");
    expect(nativeTaskProgress(TODOS, true, true).map((item) => item.state)).toEqual([
      "done",
      "needs_input",
      "waiting",
    ]);
  });

  it("counts the steps in each state", () => {
    expect(planTally(stepProgress(steps, entries, false))).toEqual({
      waiting: 0,
      ready: 1,
      running: 0,
      stopped: 1,
      queued: 0,
      needs_input: 0,
      done: 2,
      failed: 0,
    });
  });

  it("reads a plan's name, and none when the entry has no name", () => {
    expect(planName(plan(0, ["a"]))).toBe("The plan");
    expect(planName({ ...plan(0, ["a"]), content: { steps: [] } })).toBeNull();
    expect(planName(null)).toBeNull();
  });

  it("counts failed steps as finished, and waiting or stopped ones as not", () => {
    const written = [
      status(1, "a", "done"),
      status(2, "b", "failed"),
      status(3, "c", "needs_input"),
      status(4, "d", "started"),
    ];
    const progress = stepProgress(planSteps(plan(0, ["a"], ["b"], ["c"], ["d"])), written, false);
    expect(finishedTaskCount(progress)).toBe(2);
  });

  it("makes a step ready once every step it depends on is done", () => {
    const chain = planSteps(plan(0, ["a"], ["b", ["a"]], ["c", ["a", "b"]]));
    const states = (written: JournalEntry[]) =>
      stepProgress(chain, written, false).map((item) => item.state);
    expect(states([])).toEqual(["ready", "waiting", "waiting"]);
    expect(states([status(1, "a", "done")])).toEqual(["done", "ready", "waiting"]);
    expect(states([status(1, "a", "done"), status(2, "b", "failed")])).toEqual([
      "done",
      "failed",
      "waiting",
    ]);
  });

  it("finds the failed tasks a task can't start for, through tasks that haven't started", () => {
    const branching = planSteps(
      plan(
        0,
        ["explore"],
        ["fix", ["explore"]],
        ["docs", ["explore"]],
        ["suite", ["fix"]],
        ["pr", ["suite", "docs"]],
      ),
    );
    const blockedBy = (written: JournalEntry[]) =>
      Object.fromEntries(failedUpstream(stepProgress(branching, written, false)));
    const fixFailed = [status(1, "explore", "done"), status(2, "fix", "failed")];
    // pr waits on fix through suite; docs is ready, so nothing holds it up.
    expect(blockedBy(fixFailed)).toEqual({ suite: ["fix"], pr: ["fix"] });
    // Two failures upstream come nearest first.
    expect(blockedBy([...fixFailed, status(3, "docs", "failed")])).toEqual({
      suite: ["fix"],
      pr: ["docs", "fix"],
    });
    // Once fix runs again, the tasks after it are only waiting.
    expect(blockedBy([...fixFailed, status(3, "fix", "started")])).toEqual({});
  });

  it("lists the steps the agent named in statuses when there is no plan", () => {
    const named = stepsWithoutPlan([
      status(0, "a", "started"),
      status(1, "a", "done"),
      status(2, "b", "needs_input"),
    ]);
    expect(named.map((step) => [step.id, step.name])).toEqual([
      ["a", "a"],
      ["b", "b"],
    ]);
  });
});

describe("isPlanComplete", () => {
  // Deliberately out of order: the dependency graph identifies the final step.
  const steps = planSteps(plan(0, ["report", ["work"]], ["explore"], ["work", ["explore"]]));

  it.each([undefined, "started", "needs_input", "failed", "done"])(
    "uses the final step's newest status (%s), regardless of earlier statuses",
    (finalStatus) => {
      const entries = finalStatus ? [status(1, "report", finalStatus)] : [];
      const progress = stepProgress(steps, entries, true);
      expect(isPlanComplete(progress)).toBe(finalStatus === "done");
    },
  );

  it("requires every independent branch to finish", () => {
    const branches = planSteps(plan(0, ["explore"], ["code", ["explore"]], ["docs", ["explore"]]));
    const entries = [status(1, "docs", "done")];
    expect(isPlanComplete(stepProgress(branches, entries, false))).toBe(false);
    entries.push(status(2, "code", "done"));
    expect(isPlanComplete(stepProgress(branches, entries, false))).toBe(true);
    expect(isPlanComplete([])).toBe(false);
  });

  it("does not infer unchanged legacy graphs across missing history", () => {
    const original = plan(1, ["review"], ["report", ["review"]]);
    const independent = plan(4, ["review"], ["report"]);
    const reviewing = status(5, "review", "started");
    const reported = status(6, "report", "done");
    const restored = plan(200, ["review"], ["report", ["review"]]);
    const sparse = [original, reviewing, reported, restored];
    const complete = [
      original,
      status(2, "review", "done"),
      status(3, "report", "done"),
      independent,
      reviewing,
      reported,
      ...Array.from({ length: 193 }, (_, index) => journalEntry(index + 7)),
      restored,
    ];
    for (const entries of [sparse, complete]) {
      const revision = planGraphRevision(entries);
      expect(revision).toBe(200);
      expect(isPlanComplete(stepProgress(planSteps(restored), entries, false), revision)).toBe(
        false,
      );
    }
    // The server can establish an unchanged graph despite gaps in the loaded history.
    const saved = { ...restored, content: { ...restored.content, graph_revision: 1 } };
    const entries = [...sparse.slice(0, -1), saved];
    expect(planGraphRevision(entries)).toBe(1);
    expect(isPlanComplete(stepProgress(planSteps(saved), entries, false), 1)).toBe(true);
  });

  it("reopens after a restart, new invocation, or replan with another final step", () => {
    const entries = [status(1, "report", "done")];
    expect(isPlanComplete(stepProgress(steps, entries, false))).toBe(true);
    for (const next of [
      status(2, "report", "started"),
      status(2, "work", "started"),
      status(2, "work", "needs_input"),
      journalEntry(2, { kind: "plan_status", content: { status: "started" } }),
    ]) {
      expect(isPlanComplete(stepProgress(steps, [...entries, next], true))).toBe(false);
    }
    const replanned = [
      ...steps,
      { id: "publish", name: "Publish", goal: null, depends_on: ["report"] },
    ];
    expect(isPlanComplete(stepProgress(replanned, entries, false))).toBe(false);

    const inserted = plan(
      4,
      ["explore"],
      ["work", ["explore"]],
      ["review", ["work"]],
      ["report", ["review"]],
    );
    const insertedEntries = [
      status(1, "explore", "done"),
      status(2, "work", "done"),
      status(3, "report", "done"),
      inserted,
    ];
    const insertedProgress = stepProgress(planSteps(inserted), insertedEntries, false);
    expect(isPlanComplete(insertedProgress, inserted.position)).toBe(false);
    expect(pausedLabel(insertedProgress, insertedEntries, false)).toBe("Paused");
    expect(taskPreviewText(insertedProgress, null, inserted.position)).toBe("Next: review");
    const legacyEntries = [
      ...insertedEntries,
      { ...inserted, position: 5, content: { ...inserted.content, graph_revision: null } },
    ];
    expect(pausedLabel(insertedProgress, legacyEntries, false)).toBe("Paused");

    for (const stableRevision of [true, false]) {
      const independent = plan(0, ["review"], ["report"]);
      const reviewing = status(1, "review", "started");
      const reported = status(2, "report", "done");
      const dependent = plan(3, ["review"], ["report", ["review"]]);
      if (stableRevision) {
        for (const entry of [independent, reviewing, reported])
          entry.content.graph_revision = "graph-1";
        dependent.content.graph_revision = "graph-2";
      }
      const dependencyEntries = [independent, reviewing, reported, dependent];
      const revision = planGraphRevision(dependencyEntries);
      const dependencyProgress = stepProgress(planSteps(dependent), dependencyEntries, false);
      expect(isPlanComplete(dependencyProgress, revision)).toBe(false);
      expect(pausedLabel(dependencyProgress, dependencyEntries, false)).toBe("Paused");
      expect(taskPreviewText(dependencyProgress, null, revision)).toBe("Paused: review");
      expect(
        isPlanComplete(stepProgress(planSteps(dependent), dependencyEntries, true), revision),
      ).toBe(false);
      const finishedEntries = [
        ...dependencyEntries,
        status(4, "review", "done"),
        status(5, "report", "done"),
      ];
      expect(
        isPlanComplete(stepProgress(planSteps(dependent), finishedEntries, false), revision),
      ).toBe(true);
    }

    const unchanged = plan(2, ["explore"], ["work", ["explore"]], ["report", ["work"]]);
    const saved = { ...unchanged, position: 4, workflow_id: "a".repeat(32) };
    const savedEntries = [
      plan(0, ["work"], ["report", ["work"]]),
      status(1, "work", "done"),
      unchanged,
      status(3, "report", "done"),
      saved,
    ];
    const savedProgress = stepProgress(planSteps(saved), savedEntries, false);
    expect(pausedLabel(savedProgress, savedEntries, false)).toBeNull();
    expect(planGraphRevision(savedEntries)).toBe(unchanged.position);
    expect(taskPreviewText(savedProgress, null, planGraphRevision(savedEntries))).toBe("All done");
    const partialEntries = [
      ...savedEntries
        .filter((entry) => entry.kind !== "plan")
        .map((entry) => ({
          ...entry,
          content: { ...entry.content, graph_revision: "graph-0" },
        })),
      { ...saved, content: { ...saved.content, graph_revision: "graph-0" } },
    ];
    expect(
      pausedLabel(stepProgress(planSteps(saved), partialEntries, false), partialEntries, false),
    ).toBeNull();
    const forkedEntries = [
      { ...saved, position: 0, content: { ...saved.content, graph_revision: "graph-0" } },
      status(1, "work", "done"),
      status(2, "report", "done", { content: { status: "done", graph_revision: "graph-0" } }),
    ];
    expect(
      isPlanComplete(
        stepProgress(planSteps(saved), forkedEntries, false),
        planGraphRevision(forkedEntries),
      ),
    ).toBe(true);
  });

  it.each(["a", "b"])("compares %s with its own branch's completion", (upstream) => {
    const branches = planSteps(plan(0, ["a"], ["b"], ["report-a", ["a"]], ["report-b", ["b"]]));
    const entries = [
      status(1, "report-a", "done"),
      status(2, upstream, "started"),
      status(3, "report-b", "done"),
    ];
    expect(isPlanComplete(stepProgress(branches, entries, true))).toBe(upstream === "b");
  });

  it("requires every native task to be done", () => {
    const tasks: NativeTask[] = [
      { content: "Work", status: "pending", activeForm: "Working" },
      { content: "Report", status: "completed", activeForm: "Reporting" },
    ];
    expect(isPlanComplete(nativeTaskProgress(tasks, true))).toBe(false);
    expect(
      isPlanComplete(
        nativeTaskProgress(
          tasks.map((task) => ({ ...task, status: "completed" })),
          true,
        ),
      ),
    ).toBe(true);
  });
});

describe("pausedLabel", () => {
  const chain = plan(0, ["a"], ["b", ["a"]]);
  const label = (entries: JournalEntry[], working = false) =>
    pausedLabel(stepProgress(planSteps(chain), entries, working), entries, working);

  it("says an idle list paused while the agent could run a task and none waits for you", () => {
    const entries = [chain, status(1, "a", "done")];
    expect(label(entries)).toBe("Paused");
    expect(label(entries, true)).toBeNull();
    expect(label([chain, status(1, "a", "done", { scheduled_task_run_id: RUN })])).toBe(
      "Run ended",
    );
  });

  it("says nothing once only tasks waiting for the user or queued are left", () => {
    expect(label([chain, status(1, "a", "done"), status(2, "b", "needs_input")])).toBeNull();
    expect(
      label([
        chain,
        status(1, "a", "done"),
        status(2, "b", "queued", { content: { status: "queued", text: "Wait for slot" } }),
      ]),
    ).toBeNull();
    expect(
      label([
        chain,
        status(1, "a", "queued", { content: { status: "queued", text: "Wait for slot" } }),
      ]),
    ).toBeNull();
    expect(label([chain, status(1, "a", "done"), status(2, "b", "done")])).toBeNull();
  });

  it("does not offer to resume earlier steps after the final step is done", () => {
    expect(label([chain, status(1, "b", "done")])).toBeNull();
    expect(label([chain, status(1, "b", "done", { scheduled_task_run_id: RUN })])).toBeNull();
  });
});

const TODOS: NativeTask[] = [
  { content: "Add the flag", status: "completed", activeForm: "Adding the flag" },
  { content: "Document it", status: "in_progress", activeForm: "Documenting it" },
  { content: "Run the tests", status: "pending", activeForm: "Running the tests" },
];

describe("nativeTaskProgress", () => {
  it("maps the agent's own list to tasks with no dependencies or history", () => {
    const progress = nativeTaskProgress(TODOS, true);
    expect(progress.map((item) => [item.step.name, item.state, item.activeForm])).toEqual([
      ["Add the flag", "done", null],
      ["Document it", "running", "Documenting it"],
      ["Run the tests", "waiting", null],
    ]);
    expect(progress.every((item) => item.native && item.step.depends_on.length === 0)).toBe(true);
  });

  it("stops an item in progress while the session is idle, and never marks one ready", () => {
    expect(nativeTaskProgress(TODOS, false).map((item) => item.state)).toEqual([
      "done",
      "stopped",
      "waiting",
    ]);
  });
});

describe("sessionTaskList", () => {
  it("uses the agent's own list while the session has no plan", () => {
    const list = sessionTaskList([journalEntry(0)], TODOS, true);
    expect(list.native).toBe(true);
    expect(list.plan).toBeNull();
    expect(list.progress).toHaveLength(3);
  });

  it("uses the plan, or statuses written without one, over the agent's own list", () => {
    const withPlan = sessionTaskList([plan(0, ["profile"])], TODOS, true);
    expect(withPlan.native).toBe(false);
    expect(withPlan.progress.map((item) => item.step.id)).toEqual(["profile"]);

    const statusesOnly = sessionTaskList([status(0, "objective", "started")], TODOS, true);
    expect(statusesOnly.native).toBe(false);
    expect(statusesOnly.progress.map((item) => item.step.id)).toEqual(["objective"]);
  });

  it("treats an explicit clear as a boundary and restores only on new plan, status, or fresh native todos", () => {
    const cleared = journalEntry(3, {
      kind: "plan",
      content: { name: "", version: 2, source: "agent", steps: [], cleared: true },
    });
    expect(isClearedPlan(cleared)).toBe(true);
    expect(isClearedPlan(plan(0, ["a"]))).toBe(false);

    // Server wipes pre-clear native todos on clear, so Tasks shows empty without fallback to old statuses.
    const afterClear = sessionTaskList([plan(0, ["a"]), status(1, "a", "done"), cleared], [], true);
    expect(afterClear).toEqual({ plan: null, progress: [], native: false });

    // Fresh native todos published after the clear restore the native list.
    const freshNative = sessionTaskList(
      [plan(0, ["a"]), status(1, "a", "done"), cleared],
      TODOS,
      true,
    );
    expect(freshNative.native).toBe(true);
    expect(freshNative.plan).toBeNull();
    expect(freshNative.progress).toHaveLength(3);

    // A later plan reusing the same step ID does not inherit old statuses from before the clear.
    const nextPlan = plan(4, ["a"]);
    const reused = sessionTaskList(
      [plan(0, ["a"]), status(1, "a", "done"), cleared, nextPlan],
      TODOS,
      false,
    );
    expect(reused.plan).toBe(nextPlan);
    expect(reused.progress.map((item) => item.state)).toEqual(["ready"]);
    expect(reused.progress[0].status).toBeNull();

    // A new standalone status after the clear appears without resurrecting pre-clear statuses.
    const postClearStatus = sessionTaskList(
      [plan(0, ["a"]), status(1, "a", "done"), cleared, status(4, "b", "started")],
      TODOS,
      true,
    );
    expect(postClearStatus.native).toBe(false);
    expect(postClearStatus.progress.map((item) => [item.step.id, item.state])).toEqual([
      ["b", "running"],
    ]);
  });
});

describe("taskPreviewText", () => {
  it.each([undefined, "started", "needs_input", "failed"])(
    "summarizes a completed plan despite a stale upstream status (%s)",
    (upstreamStatus) => {
      const steps = planSteps(plan(0, ["work"], ["report", ["work"]]));
      const entries = [
        ...(upstreamStatus ? [status(1, "work", upstreamStatus)] : []),
        status(2, "report", "done"),
      ];
      for (const working of [false, true]) {
        const progress = stepProgress(steps, entries, working);
        expect(taskPreviewText(progress)).toBe(
          upstreamStatus === "failed" ? "Finished, 1 failed" : "All done",
        );
      }
    },
  );

  it("names the task in progress, else the next one, else how the list ended", () => {
    expect(taskPreviewText([])).toBeNull();
    expect(taskPreviewText(nativeTaskProgress(TODOS, true))).toBe("Documenting it");
    const next = stepProgress(
      planSteps(plan(0, ["profile"], ["ship", ["profile"]])),
      [status(1, "profile", "done")],
      false,
    );
    expect(taskPreviewText(next)).toBe("Next: ship");
    expect(taskPreviewText(next, "Paused")).toBe("Paused · Next: ship");
    // A task waiting for the user comes first, even while another one runs.
    const asking = stepProgress(
      planSteps(plan(0, ["deploy"], ["approve"])),
      [status(1, "deploy", "started"), status(2, "approve", "needs_input")],
      true,
    );
    expect(taskPreviewText(asking)).toBe("Waiting for you: approve");
    expect(taskPreviewLead(asking)).toEqual({ state: "needs_input", blocked: false });
    const followUp = stepProgress(
      planSteps(plan(0, ["deploy"], ["report", ["deploy"]])),
      [status(1, "deploy", "started"), status(2, "report", "done")],
      true,
      true,
    );
    expect(taskPreviewText(followUp)).toBe("Waiting for you: deploy");
    // A task left started while the session is idle says so.
    const stopped = stepProgress(
      planSteps(plan(0, ["deploy"])),
      [status(1, "deploy", "started")],
      false,
    );
    expect(taskPreviewText(stopped)).toBe("Paused: deploy");
    expect(taskPreviewLead(stopped)).toEqual({ state: "stopped", blocked: false });
    expect(taskPreviewText(nativeTaskProgress(TODOS, false))).toBe("Paused: Document it");
    const done = nativeTaskProgress([{ ...TODOS[0] }], false);
    expect(taskPreviewText(done)).toBe("All done");
    expect(taskPreviewLead(done)).toEqual({ state: "done", blocked: false });
    const failed = stepProgress(planSteps(plan(0, ["a"])), [status(1, "a", "failed")], false);
    expect(taskPreviewText(failed)).toBe("Finished, 1 failed");
    expect(taskPreviewLead(failed)).toEqual({ state: "failed", blocked: false });
    // A queued step ranks after needs_input, running and stopped, and before ready.
    const queued = stepProgress(
      planSteps(plan(0, ["hold"], ["next"])),
      [status(1, "hold", "queued", { content: { status: "queued", text: "Wait for slot" } })],
      false,
    );
    expect(taskPreviewText(queued)).toBe("Queued: hold");
    expect(taskPreviewLead(queued)).toEqual({ state: "queued", blocked: false });
    const stoppedBeforeQueued = stepProgress(
      planSteps(plan(0, ["work"], ["hold"])),
      [
        status(1, "work", "started"),
        status(2, "hold", "queued", { content: { status: "queued", text: "Wait for slot" } }),
      ],
      false,
    );
    expect(taskPreviewText(stoppedBeforeQueued)).toBe("Paused: work");
    expect(taskPreviewLead(stoppedBeforeQueued)).toEqual({ state: "stopped", blocked: false });
  });

  it("names the failure when only tasks that can't start because of it are left", () => {
    const heldUp = stepProgress(
      planSteps(plan(0, ["fix"], ["suite", ["fix"]], ["pr", ["suite"]])),
      [status(1, "fix", "failed")],
      false,
    );
    expect(taskPreviewText(heldUp)).toBe("Failed: fix");
  });
});

describe("fetchJournalEntryPosition", () => {
  const respond = (body: unknown, code = 200) =>
    vi
      .mocked(authenticatedFetch)
      .mockResolvedValueOnce(new Response(JSON.stringify(body), { status: code }));

  it("places an entry just after the one before it, or first", async () => {
    respond({ object: "list", data: [{ position: 4 }] });
    await expect(fetchJournalEntryPosition("session", "entry")).resolves.toBe(5);
    expect(vi.mocked(authenticatedFetch).mock.calls.at(-1)?.[0]).toBe(
      "/v1/sessions/session/journal?order=desc&after=entry&limit=1",
    );
    respond({ object: "list", data: [] });
    await expect(fetchJournalEntryPosition("session", "entry")).resolves.toBe(0);
  });

  it("reports an entry the journal doesn't hold, and rejects other failures", async () => {
    respond({ error: { code: "stale_cursor", message: "stale_cursor: no such entry" } }, 400);
    await expect(fetchJournalEntryPosition("session", "elsewhere")).resolves.toBeNull();
    respond({ error: { code: "server_error", message: "Try again" } }, 500);
    await expect(fetchJournalEntryPosition("session", "entry")).rejects.toThrow("500");
  });
});

describe("motherPlan step links and 5-state derivation", () => {
  const link = (position: number, step: string, sid: string) =>
    journalEntry(position, {
      kind: "dispatch",
      step,
      author: { type: "omnigent" },
      content: { session_id: sid },
    });

  it("resolves dispatch links, manual relinks, clears, and run resets", () => {
    const entries = [
      link(1, "build", "c1"),
      link(2, "build", "c2"),
      link(3, "build", "c1"),
      status(4, "build", "started"),
      status(5, "build", "queued", {
        content: { status: "queued", text: "Swap", linked_sessions: ["c3"] },
      }),
      status(6, "build", "started"),
      link(7, "deploy", "c4"),
      status(8, "deploy", "started", {
        content: { status: "started", text: null, linked_sessions: [] },
      }),
    ];
    const links = resolveStepLinks(entries);
    expect(links.get("build")).toEqual(["c3"]);
    expect(links.get("deploy")).toEqual([]);
    expect(hasAnyStepLink(entries)).toBe(true);

    const nextRun = [
      ...entries,
      journalEntry(9, { kind: "plan_status", content: { status: "started" } }),
    ];
    expect(resolveStepLinks(nextRun).size).toBe(0);
    expect(hasAnyStepLink(nextRun)).toBe(false);
  });

  it("derives strictly the 5 mother-plan states and honors precedence rules", () => {
    const steps = planSteps(
      plan(
        0,
        ["running-step"],
        ["waiting-step"],
        ["idle-with-started"],
        ["idle-with-queued"],
        ["idle-bare"],
        ["archived-step"],
        ["bare-no-child"],
        ["dep-pending", ["bare-no-child"]],
        ["done-override"],
        ["failed-override"],
        ["mother-offered-window"],
        ["unlinked-started"],
      ),
    );
    const entries = [
      link(1, "running-step", "c-run"),
      link(2, "waiting-step", "c-run"),
      link(3, "waiting-step", "c-wait"),
      link(4, "idle-with-started", "c-idle"),
      status(5, "idle-with-started", "started", {
        content: { status: "started", text: "Verifying PR diff" },
      }),
      link(6, "idle-with-queued", "c-idle"),
      status(7, "idle-with-queued", "queued", {
        content: { status: "queued", text: "Waiting for fn queue" },
      }),
      link(8, "idle-bare", "c-idle"),
      link(9, "archived-step", "c-arch"),
      link(10, "done-override", "c-run"),
      status(11, "done-override", "done", { content: { status: "done", text: "Accepted" } }),
      link(12, "failed-override", "c-wait"),
      status(13, "failed-override", "failed", { content: { status: "failed", text: "Aborted" } }),
      link(14, "mother-offered-window", "c-offered"),
      status(15, "unlinked-started", "started", {
        content: { status: "started", text: "Drafting release" },
      }),
    ];
    const linkedSessions = new Map<string, LinkedSessionLive>([
      ["c-run", { id: "c-run", title: "worker:run", busy: true, pending_elicitations_count: 0 }],
      ["c-wait", { id: "c-wait", title: "worker:wait", busy: true, pending_elicitations_count: 1 }],
      [
        "c-idle",
        { id: "c-idle", title: "worker:idle", busy: false, pending_elicitations_count: 0 },
      ],
      [
        "c-arch",
        {
          id: "c-arch",
          title: "worker:arch",
          busy: false,
          archived: true,
          pending_elicitations_count: 0,
        },
      ],
      // Mother 30-min triage offer: server display_count is 0 while child is busy running -> running (在做)!
      [
        "c-offered",
        { id: "c-offered", title: "worker:offered", busy: true, pending_elicitations_count: 0 },
      ],
    ]);

    const progress = stepProgress(steps, entries, true, false, {
      motherPlan: true,
      selfWorking: false,
      linkedSessions,
    });
    const byId = Object.fromEntries(progress.map((item) => [item.step.id, item]));

    // Never emits ready, waiting, or stopped on mother plans.
    for (const item of progress) {
      expect(["running", "needs_input", "queued", "done", "failed"]).toContain(item.state);
    }

    expect(byId["running-step"].state).toBe("running");
    expect(byId["waiting-step"].state).toBe("needs_input");
    expect(byId["waiting-step"].derivedChildWait).toEqual({
      sessionId: "c-wait",
      label: "worker:wait",
    });
    expect(byId["idle-with-started"].state).toBe("running");
    expect(byId["idle-with-started"].status?.content.text).toBe("Verifying PR diff");
    expect(byId["idle-with-queued"].state).toBe("queued");
    expect(byId["idle-with-queued"].status?.content.text).toBe("Waiting for fn queue");
    expect(byId["idle-bare"].state).toBe("running");
    expect(byId["idle-bare"].derivedReason).toBe("Linked session idle, awaiting parent");
    expect(byId["archived-step"].state).toBe("queued");
    expect(byId["archived-step"].derivedReason).toBe("Linked session archived");
    expect(byId["bare-no-child"].state).toBe("queued");
    expect(byId["bare-no-child"].derivedReason).toBe("Waiting for a session");
    expect(byId["dep-pending"].state).toBe("queued");
    expect(byId["dep-pending"].derivedReason).toBe("Waiting for bare-no-child to finish");
    expect(byId["done-override"].state).toBe("done");
    expect(byId["done-override"].linkedSessions).toHaveLength(1);
    expect(byId["failed-override"].state).toBe("failed");
    expect(byId["mother-offered-window"].state).toBe("running");
    // Unlinked started step stays queued when only sibling workers run (selfWorking=false).
    expect(byId["unlinked-started"].state).toBe("queued");
    expect(pausedLabel(progress, entries, false, undefined, true)).toBeNull();
    expect(taskPreviewText(progress, null)).toBe("Waiting for you: waiting-step");

    // Ordinary non-mother session still computes ready / waiting / stopped / Paused unchanged.
    const ordinary = stepProgress(
      planSteps(plan(0, ["a"], ["b", ["a"]])),
      [status(1, "a", "started")],
      false,
    );
    expect(ordinary.map((item) => item.state)).toEqual(["stopped", "waiting"]);
    expect(pausedLabel(ordinary, [status(1, "a", "started")], false)).toBe("Paused");
  });

  it("derives queued or running on unavailable linked sessions without falsely reporting idle", () => {
    const steps = planSteps(plan(0, ["unavail-bare"], ["unavail-started"]));
    const entries = [
      link(1, "unavail-bare", "c-missing-1"),
      link(2, "unavail-started", "c-missing-2"),
      status(3, "unavail-started", "started", { content: { status: "started", text: null } }),
    ];
    const progress = stepProgress(steps, entries, false, false, {
      motherPlan: true,
      selfWorking: false,
      linkedSessions: new Map(),
    });
    const byId = Object.fromEntries(progress.map((item) => [item.step.id, item]));
    expect(byId["unavail-bare"].state).toBe("queued");
    expect(byId["unavail-bare"].derivedReason).toBe("Linked session unavailable");
    expect(byId["unavail-bare"].linkedSessions?.[0]).toMatchObject({
      label: "c-missin",
      fullLabel: "Linked session unavailable",
      status: "unavailable",
      available: false,
    });
    expect(byId["unavail-started"].state).toBe("running");
    expect(byId["unavail-started"].derivedReason).toBe("Linked session unavailable");

    // Redacted links keep unavailable chip without leaking raw IDs; genuine [] still clears.
    const secretId = "9".repeat(32);
    const redactEntries = [
      plan(0, ["redacted-dispatch"], ["redacted-relink"], ["explicit-clear"]),
      {
        ...link(1, "redacted-dispatch", secretId),
        content: { redacted: true },
      },
      status(2, "redacted-relink", "started", {
        content: { status: "started", text: null, linked_sessions: [], redacted_links: 1 },
      }),
      link(3, "explicit-clear", "c-old"),
      status(4, "explicit-clear", "queued", {
        content: { status: "queued", text: "Cleared", linked_sessions: [] },
      }),
    ];
    const resolvedRedact = resolveStepLinks(redactEntries);
    expect(resolvedRedact.get("redacted-dispatch")).toEqual(["redacted:hidden"]);
    expect(resolvedRedact.get("redacted-relink")).toEqual(["redacted:hidden"]);
    expect(resolvedRedact.get("explicit-clear")).toEqual([]);
    const redactedChip = classifyLinkedSession("redacted:hidden", undefined);
    expect(redactedChip).toMatchObject({
      label: "—",
      fullLabel: "Linked session unavailable",
      status: "unavailable",
      available: false,
    });

    // Sixteen hidden dispatches never crowd out a readable waiting child from links or derived state.
    const hiddenSpam = Array.from({ length: 16 }, (_, idx) => ({
      ...link(idx + 1, "crowded", `${idx}`.padStart(32, "a")),
      content: { redacted: true },
    }));
    const waitingReadable = "b".repeat(32);
    const spamEntries = [plan(0, ["crowded"]), ...hiddenSpam, link(17, "crowded", waitingReadable)];
    const crowdedLinks = resolveStepLinks(spamEntries);
    expect(crowdedLinks.get("crowded")).toEqual([waitingReadable, "redacted:hidden"]);
    const crowdedList = sessionTaskList(spamEntries, [], false, false, {
      motherPlan: true,
      linkedSessions: new Map([
        [
          waitingReadable,
          {
            id: waitingReadable,
            title: "worker:wait",
            busy: false,
            pending_elicitations_count: 1,
          },
        ],
      ]),
    });
    expect(crowdedList.progress[0].state).toBe("needs_input");
    expect(crowdedList.progress[0].derivedChildWait?.sessionId).toBe(waitingReadable);
    expect(crowdedList.progress[0].linkedSessions?.map((c) => c.id)).toEqual([
      waitingReadable,
      "redacted:hidden",
    ]);

    // Native task fallback never inherits motherPlan=true even when options pass motherPlan.
    const nativeList = sessionTaskList([], [TODOS[2]!], false, false, {
      motherPlan: true,
    });
    expect(nativeList.native).toBe(true);
    expect(nativeList.motherPlan).toBeUndefined();
  });

  it("ignores outdated status and links when a changed step gets a new wait", () => {
    const revision = plan(3, ["a"], ["b"]);
    revision.content.work_since = { a: 3 };
    const entries = [
      plan(0, ["a"], ["b"]),
      journalEntry(1, { kind: "dispatch", step: "a", content: { session_id: "old" } }),
      status(2, "a", "done"),
      revision,
    ];
    const current = (position: number) =>
      sessionTaskList(entries, [], false, false, {
        stepWaits: {
          a: [{ kind: "user_card", id: "card", elicitation_id: "card", active: true, position }],
        },
      }).progress[0];
    expect(current(1).state).toBe("ready");
    expect(current(4).state).toBe("needs_input");
    expect(current(4).linkedSessions).toBeUndefined();
    expect(current(4).derivedUserCardWait?.elicitationId).toBe("card");
  });

  it("derives automatic waits with precedence, workflow guard, rollback safety, and live card clear", () => {
    const now = 1_800_000_000;
    const steps = planSteps(
      plan(
        0,
        ["card"],
        ["timer"],
        ["peer"],
        ["peer-fail"],
        ["peer-recovered"],
        ["done-step"],
        ["constructor"],
      ),
    );
    const entries = [
      status(1, "done-step", "done", { content: { status: "done", text: "Shipped" } }),
      status(5, "peer-fail", "queued", { content: { status: "queued", text: "Retrying later" } }),
      // Non-session dispatches are ignored by resolveStepLinks (rollback-safe reader).
      {
        id: "d-card",
        position: 2,
        created_at: now - 10,
        scheduled_task_run_id: null,
        step: "card",
        author: { type: "omnigent" as const },
        kind: "dispatch" as const,
        content: { wait_kind: "user_card", elicitation_id: "elicit_1", qid: "q111111" },
      },
      {
        id: "d-peer",
        position: 3,
        created_at: now - 10,
        scheduled_task_run_id: null,
        step: "peer",
        author: { type: "omnigent" as const },
        kind: "dispatch" as const,
        content: { wait_kind: "peer_message", peer_id: "p1", receiver_session_id: "conv_peer1" },
      },
      {
        id: "d-timer",
        position: 4,
        created_at: now - 10,
        scheduled_task_run_id: null,
        step: "timer",
        author: { type: "omnigent" as const },
        kind: "dispatch" as const,
        content: {
          wait_kind: "timer",
          timer_id: "t1",
          fire_at: now + 600,
          repeat: false,
          durable: true,
        },
      },
    ];
    expect(resolveStepLinks(entries).size).toBe(0);

    const stepWaits = {
      card: [
        {
          kind: "user_card" as const,
          id: "elicit_1",
          active: true,
          elicitation_id: "elicit_1",
          qid: "q111111",
        },
        { kind: "timer" as const, id: "t-lower", active: true, fire_at: now + 100 },
      ],
      timer: [
        { kind: "timer" as const, id: "t-late", active: true, durable: true, fire_at: now + 1200 },
        { kind: "timer" as const, id: "t-early", active: true, durable: true, fire_at: now + 300 },
        {
          kind: "peer_message" as const,
          id: "p-on-timer",
          active: true,
          peer_session_id: "conv_peer1",
        },
      ],
      peer: [
        { kind: "peer_message" as const, id: "p1", active: true, peer_session_id: "conv_peer1" },
      ],
      "peer-fail": [
        {
          kind: "peer_message" as const,
          id: "p-exp",
          active: false,
          position: 4,
          peer_session_id: "conv_peer1",
          terminal_state: "expired",
        },
      ],
      "peer-recovered": [
        {
          kind: "peer_message" as const,
          id: "p-old-fail",
          active: false,
          peer_session_id: "conv_peer1",
          terminal_state: "expired",
        },
        {
          kind: "peer_message" as const,
          id: "p-new-ok",
          active: false,
          peer_session_id: "conv_peer1",
          terminal_state: null,
        },
      ],
      "done-step": [
        {
          kind: "user_card" as const,
          id: "elicit_done",
          active: true,
          elicitation_id: "elicit_done",
          qid: "q999999",
        },
      ],
    };
    const linked = new Map([
      [
        "conv_peer1",
        { id: "conv_peer1", title: "core", busy: false, pending_elicitations_count: 0 },
      ],
    ]);

    const derived = stepProgress(steps, entries, false, false, {
      motherPlan: true,
      linkedSessions: linked,
      stepWaits,
      nowSeconds: now,
    });
    const byId = Object.fromEntries(derived.map((item) => [item.step.id, item]));
    expect(byId.card.state).toBe("needs_input");
    expect(byId.card.derivedUserCardWait).toEqual({ elicitationId: "elicit_1", qid: "q111111" });
    expect(byId.card.derivedReason).toBe("Answer card #q111111");
    expect(byId.timer.state).toBe("queued");
    expect(byId.timer.derivedReason).toMatch(/^Queued until \d{2}:\d{2}$/);
    expect(byId.peer.state).toBe("queued");
    expect(byId.peer.derivedReason).toBe("Waiting for core reply");
    expect(byId.peer.peerWaitChips?.[0]?.id).toBe("conv_peer1");
    // Newer explicit queued status (position 5 > terminal peer position 4) clears error text.
    expect(byId["peer-fail"].state).toBe("queued");
    expect(byId["peer-fail"].derivedReason).toBeUndefined();
    expect(byId["peer-fail"].peerWaitChips ?? []).toHaveLength(0);
    // Step ID matching an Object.prototype property never reads inherited properties.
    expect(derived.find((item) => item.step.id === "constructor")?.state).toBe("queued");
    // Without a newer status, terminal peer failure stays surfaced.
    const rawFailProgress = stepProgress(planSteps(plan(0, ["peer-fail"])), [], false, false, {
      motherPlan: true,
      linkedSessions: linked,
      stepWaits: {
        "peer-fail": [
          {
            kind: "peer_message",
            id: "p-exp-only",
            active: false,
            position: 4,
            peer_session_id: "conv_peer1",
            terminal_state: "expired",
          },
        ],
      },
      nowSeconds: now,
    });
    expect(rawFailProgress[0].derivedReason).toBe("Peer reply failed: expired (core)");
    // Durable overdue timer (>30s past fire_at) stays queued; non-durable overdue clears.
    const overdueTimerProgress = stepProgress(
      planSteps(plan(0, ["dur"], ["mem"])),
      [],
      false,
      false,
      {
        motherPlan: true,
        stepWaits: {
          dur: [{ kind: "timer", id: "t-dur", active: true, durable: true, fire_at: now - 60 }],
          mem: [{ kind: "timer", id: "t-mem", active: true, durable: false, fire_at: now - 60 }],
        },
        nowSeconds: now,
      },
    );
    expect(overdueTimerProgress[0].derivedReason).toMatch(/^Queued until \d{2}:\d{2}$/);
    expect(overdueTimerProgress[1].derivedReason).toBe("Waiting for a session");
    // Latest replied peer clears an older terminal failure.
    expect(byId["peer-recovered"].derivedReason).toBe("Waiting for a session");
    // Explicit done always wins over active user card.
    expect(byId["done-step"].state).toBe("done");

    // Live responded elicitation clears active card wait immediately (falls through to timer).
    const afterAnswer = stepProgress(steps, entries, false, false, {
      motherPlan: true,
      linkedSessions: linked,
      stepWaits,
      respondedElicitationIds: new Set(["elicit_1"]),
      nowSeconds: now,
    });
    const cardAfter = afterAnswer.find((item) => item.step.id === "card")!;
    expect(cardAfter.state).toBe("queued");
    expect(cardAfter.derivedUserCardWait).toBeUndefined();
    expect(cardAfter.derivedReason).toMatch(/^Queued until \d{2}:\d{2}$/);

    // Saved workflows ignore automatic step_waits completely.
    const wfEntries = [{ ...plan(0, ["card"]), workflow_id: "0123456789abcdef0123456789abcdef" }];
    const wfProgress = stepProgress(planSteps(wfEntries[0]!), wfEntries, false, false, {
      stepWaits: { card: stepWaits.card },
      nowSeconds: now,
    });
    expect(wfProgress[0].state).toBe("ready");
    expect(wfProgress[0].derivedUserCardWait).toBeUndefined();
  });
});

describe("sortProgressChronologically", () => {
  it("orders by first started entry without altering live attempt startedAt semantics", () => {
    const entries: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: 100,
        content: {
          name: "Chronology",
          version: 1,
          steps: [
            { id: "late-start", name: "Late start", goal: null, depends_on: [] },
            { id: "retried", name: "Retried", goal: null, depends_on: [] },
            { id: "early-done", name: "Early done", goal: null, depends_on: [] },
            {
              id: "dispatched-then-started",
              name: "Dispatched then started",
              goal: null,
              depends_on: [],
            },
          ],
        },
      }),
      journalEntry(1, {
        kind: "dispatch",
        step: "dispatched-then-started",
        created_at: 110,
        content: { session_id: "worker-1" },
      }),
      status(2, "early-done", "started", { created_at: 120 }),
      status(3, "retried", "started", { created_at: 150 }),
      status(4, "retried", "failed", { created_at: 180 }),
      status(5, "early-done", "done", { created_at: 500 }),
      status(6, "dispatched-then-started", "started", { created_at: 200 }),
      status(7, "late-start", "started", { created_at: 300 }),
      status(8, "retried", "started", { created_at: 600 }),
    ];
    const progress = stepProgress(planSteps(entries[0]!), entries, true);
    const ordered = sortProgressChronologically(progress, entries);
    expect(ordered.map((item) => item.step.id)).toEqual([
      "early-done",
      "retried",
      "dispatched-then-started",
      "late-start",
    ]);
    // Live attempt timing stays on the latest attempt's start (600), not the first start (150).
    expect(ordered.find((item) => item.step.id === "retried")?.startedAt).toBe(600);
    // Input array is not mutated.
    expect(progress.map((item) => item.step.id)).toEqual([
      "late-start",
      "retried",
      "early-done",
      "dispatched-then-started",
    ]);
  });

  it("sorts linearly by a single effective timestamp with fallback from first start to earliest step entry to plan inclusion", () => {
    const entries: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: 100,
        content: {
          name: "Fallback",
          version: 1,
          steps: [
            { id: "plan-v1-a", name: "Plan v1 A", goal: null, depends_on: [] },
            { id: "entry-late", name: "Entry late", goal: null, depends_on: [] },
            { id: "started-tie-1", name: "Tie 1", goal: null, depends_on: [] },
            { id: "entry-early", name: "Entry early", goal: null, depends_on: [] },
            { id: "started-tie-2", name: "Tie 2", goal: null, depends_on: [] },
            { id: "plan-v1-b", name: "Plan v1 B", goal: null, depends_on: [] },
          ],
        },
      }),
      journalEntry(1, {
        kind: "plan",
        created_at: 200,
        content: {
          name: "Fallback",
          version: 2,
          steps: [
            { id: "plan-v1-a", name: "Plan v1 A", goal: null, depends_on: [] },
            { id: "entry-late", name: "Entry late", goal: null, depends_on: [] },
            { id: "started-tie-1", name: "Tie 1", goal: null, depends_on: [] },
            { id: "entry-early", name: "Entry early", goal: null, depends_on: [] },
            { id: "started-tie-2", name: "Tie 2", goal: null, depends_on: [] },
            { id: "plan-v1-b", name: "Plan v1 B", goal: null, depends_on: [] },
            { id: "plan-v2-only", name: "Plan v2 only", goal: null, depends_on: [] },
          ],
        },
      }),
      status(2, "started-tie-2", "started", { created_at: 400 }),
      status(3, "started-tie-1", "started", { created_at: 400 }),
      status(4, "entry-early", "queued", { created_at: 250 }),
      journalEntry(5, {
        kind: "note",
        step: "entry-late",
        created_at: 350,
        content: { body: "Waiting on prerequisite" },
      }),
    ];
    const progress = stepProgress(planSteps(entries[1]!), entries, true);
    expect(sortProgressChronologically(progress, entries).map((item) => item.step.id)).toEqual([
      "plan-v1-a",
      "plan-v1-b",
      "plan-v2-only",
      "entry-early",
      "entry-late",
      "started-tie-1",
      "started-tie-2",
    ]);

    const nativeItems = nativeTaskProgress(
      [
        { id: "n-1", content: "First native", status: "in_progress", activeForm: "" },
        { id: "n-2", content: "Second native", status: "pending", activeForm: "" },
      ],
      true,
    );
    expect(sortProgressChronologically(nativeItems, []).map((item) => item.step.id)).toEqual([
      "n-1",
      "n-2",
    ]);
  });

  it("interleaves mixed entry types linearly, keeps cross-type ties in original order, and puts missing times last", () => {
    const entries: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: 100,
        content: {
          name: "Mixed linear",
          version: 1,
          steps: [
            { id: "plan-v1", name: "Plan v1", goal: null, depends_on: [] },
            { id: "started-mid", name: "Started mid", goal: null, depends_on: [] },
            { id: "queued-mid", name: "Queued mid", goal: null, depends_on: [] },
            { id: "started-tie", name: "Started tie", goal: null, depends_on: [] },
            { id: "queued-tie", name: "Queued tie", goal: null, depends_on: [] },
            { id: "started-tie-2", name: "Started tie 2", goal: null, depends_on: [] },
            { id: "started-late", name: "Started late", goal: null, depends_on: [] },
          ],
        },
      }),
      journalEntry(1, {
        kind: "plan",
        created_at: 200,
        content: {
          name: "Mixed linear",
          version: 2,
          steps: [
            { id: "plan-v1", name: "Plan v1", goal: null, depends_on: [] },
            { id: "plan-tie", name: "Plan tie", goal: null, depends_on: [] },
          ],
        },
      }),
      journalEntry(2, {
        kind: "plan",
        created_at: 250,
        content: {
          name: "Mixed linear",
          version: 3,
          steps: [{ id: "plan-v3", name: "Plan v3", goal: null, depends_on: [] }],
        },
      }),
      status(3, "started-mid", "started", { created_at: 150 }),
      status(4, "queued-mid", "queued", { created_at: 180 }),
      status(5, "started-tie-2", "started", { created_at: 200 }),
      status(6, "queued-tie", "queued", { created_at: 200 }),
      status(7, "started-tie", "started", { created_at: 200 }),
      status(8, "started-late", "started", { created_at: 300 }),
    ];
    const progress = stepProgress(
      [
        { id: "missing-first", name: "Missing first", goal: null, depends_on: [] },
        { id: "plan-v1", name: "Plan v1", goal: null, depends_on: [] },
        { id: "started-mid", name: "Started mid", goal: null, depends_on: [] },
        { id: "queued-mid", name: "Queued mid", goal: null, depends_on: [] },
        { id: "missing-mid", name: "Missing mid", goal: null, depends_on: [] },
        { id: "plan-tie", name: "Plan tie", goal: null, depends_on: [] },
        { id: "started-tie", name: "Started tie", goal: null, depends_on: [] },
        { id: "queued-tie", name: "Queued tie", goal: null, depends_on: [] },
        { id: "started-tie-2", name: "Started tie 2", goal: null, depends_on: [] },
        { id: "plan-v3", name: "Plan v3", goal: null, depends_on: [] },
        { id: "started-late", name: "Started late", goal: null, depends_on: [] },
      ],
      entries,
      true,
    );
    expect(sortProgressChronologically(progress, entries).map((item) => item.step.id)).toEqual([
      "plan-v1",
      "started-mid",
      "queued-mid",
      "plan-tie",
      "started-tie",
      "queued-tie",
      "started-tie-2",
      "plan-v3",
      "started-late",
      "missing-first",
      "missing-mid",
    ]);
  });

  it("ignores entries from prior runs after plan_status or cleared plan boundaries", () => {
    const entries: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: 10,
        content: {
          name: "Old",
          version: 1,
          steps: [{ id: "a", name: "A", goal: null, depends_on: [] }],
        },
      }),
      status(1, "a", "started", { created_at: 20 }),
      journalEntry(2, { kind: "plan_status", created_at: 50, content: { status: "started" } }),
      journalEntry(3, {
        kind: "plan",
        created_at: 100,
        content: {
          name: "New",
          version: 1,
          steps: [
            { id: "a", name: "A", goal: null, depends_on: [] },
            { id: "b", name: "B", goal: null, depends_on: [] },
          ],
        },
      }),
      status(4, "b", "started", { created_at: 120 }),
      status(5, "a", "started", { created_at: 150 }),
    ];
    const progress = stepProgress(planSteps(entries[3]!), entries, true);
    expect(sortProgressChronologically(progress, entries).map((item) => item.step.id)).toEqual([
      "b",
      "a",
    ]);
  });

  it("uses minimum created_at for out-of-order timestamps and scopes to the latest scheduled run", () => {
    const outOfOrder: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: 50,
        content: {
          name: "Skewed",
          version: 1,
          steps: [
            { id: "a", name: "A", goal: null, depends_on: [] },
            { id: "b", name: "B", goal: null, depends_on: [] },
          ],
        },
      }),
      journalEntry(1, { kind: "note", step: "a", created_at: 200, content: { body: "Later" } }),
      status(2, "b", "queued", { created_at: 150 }),
      journalEntry(3, { kind: "note", step: "a", created_at: 100, content: { body: "Earlier" } }),
    ];
    const skewedProgress = stepProgress(planSteps(outOfOrder[0]!), outOfOrder, true);
    expect(
      sortProgressChronologically(skewedProgress, outOfOrder).map((item) => item.step.id),
    ).toEqual(["a", "b"]);

    // Scheduled run appends onto the existing plan without plan_status or clear.
    const scheduled: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: 10,
        content: {
          name: "Shared plan",
          version: 1,
          steps: [
            { id: "a", name: "A", goal: null, depends_on: [] },
            { id: "b", name: "B", goal: null, depends_on: [] },
          ],
        },
      }),
      status(1, "a", "started", { created_at: 20, scheduled_task_run_id: "run-1" }),
      status(2, "b", "started", { created_at: 30, scheduled_task_run_id: "run-1" }),
      status(3, "b", "started", { created_at: 100, scheduled_task_run_id: "run-2" }),
      status(4, "a", "started", { created_at: 120, scheduled_task_run_id: "run-2" }),
    ];
    const scheduledProgress = stepProgress(planSteps(scheduled[0]!), scheduled, true);
    expect(
      sortProgressChronologically(scheduledProgress, scheduled).map((item) => item.step.id),
    ).toEqual(["b", "a"]);
  });

  it("does not carry prior scheduled-run timestamps into a trailing null-run manual plan", () => {
    const trailingManualPlan: JournalEntry[] = [
      journalEntry(0, {
        kind: "plan",
        created_at: 100,
        content: {
          name: "Shared plan",
          version: 1,
          steps: [
            { id: "a", name: "A", goal: null, depends_on: [] },
            { id: "b", name: "B", goal: null, depends_on: [] },
          ],
        },
      }),
      status(1, "a", "started", { created_at: 200, scheduled_task_run_id: "run-1" }),
      status(2, "b", "started", { created_at: 300, scheduled_task_run_id: "run-1" }),
      journalEntry(3, {
        kind: "plan",
        created_at: 400,
        content: {
          name: "Shared plan",
          version: 2,
          steps: [
            { id: "a", name: "A", goal: null, depends_on: [] },
            { id: "b", name: "B", goal: null, depends_on: [] },
          ],
        },
      }),
      status(4, "a", "started", { created_at: 500 }),
      status(5, "b", "started", { created_at: 450 }),
    ];
    const progress = stepProgress(planSteps(trailingManualPlan[3]!), trailingManualPlan, true);
    expect(
      sortProgressChronologically(progress, trailingManualPlan).map((item) => item.step.id),
    ).toEqual(["b", "a"]);

    const planOnly: JournalEntry[] = [
      trailingManualPlan[0]!,
      status(1, "b", "started", { created_at: 200, scheduled_task_run_id: "run-1" }),
      status(2, "a", "started", { created_at: 300, scheduled_task_run_id: "run-1" }),
      trailingManualPlan[3]!,
    ];
    const planOnlyProgress = stepProgress(planSteps(planOnly[3]!), planOnly, true);
    expect(
      sortProgressChronologically(planOnlyProgress, planOnly).map((item) => item.step.id),
    ).toEqual(["a", "b"]);
  });
});

describe("hasIncompleteCurrentRunHistory", () => {
  it("reports gaps only while older pages exist and current run is not contiguous", () => {
    expect(hasIncompleteCurrentRunHistory([], true)).toBe(false);
    expect(hasIncompleteCurrentRunHistory([status(10, "a", "started")], false)).toBe(false);
    expect(hasIncompleteCurrentRunHistory([plan(0, ["a"]), status(5, "a", "started")], true)).toBe(
      true,
    );
    expect(
      hasIncompleteCurrentRunHistory(
        [plan(0, ["a"]), status(1, "a", "started"), status(2, "a", "done")],
        true,
      ),
    ).toBe(false);
    expect(
      hasIncompleteCurrentRunHistory(
        [
          journalEntry(10, { kind: "plan_status", content: { status: "started" } }),
          plan(11, ["a"]),
          status(12, "a", "started"),
        ],
        true,
      ),
    ).toBe(false);
    expect(
      hasIncompleteCurrentRunHistory(
        [
          journalEntry(10, { kind: "plan_status", content: { status: "started" } }),
          plan(11, ["a"]),
          status(15, "a", "started"),
        ],
        true,
      ),
    ).toBe(true);
  });
});

describe("reliableCompletedAtMap and partitionCompletedByWindow", () => {
  const BASE = 1_800_000_000;
  const WINDOW_S = COMPLETED_WINDOW_SECONDS;

  it("uses exact 48h boundary (strictly older hides, exact boundary stays) and computes nextExpiryAtMs", () => {
    const entries = [
      plan(0, ["expired"], ["exact"], ["recent"]),
      status(1, "expired", "done", { created_at: BASE - WINDOW_S - 1 }),
      status(2, "exact", "done", { created_at: BASE - WINDOW_S }),
      status(3, "recent", "done", { created_at: BASE - WINDOW_S + 10 }),
    ];
    const progress = stepProgress(planSteps(entries[0]!), entries, false);
    const map = reliableCompletedAtMap(progress, entries);
    const part = partitionCompletedByWindow(progress, map, BASE * 1000);

    expect(part.hiddenCompleted.map((item) => item.step.id)).toEqual(["expired"]);
    expect([...part.hiddenCompletedIds]).toEqual(["expired"]);
    expect(part.visibleCompleted.map((item) => item.step.id)).toEqual(["exact", "recent"]);
    expect(part.nextExpiryAtMs).toBe((BASE - WINDOW_S) * 1000 + COMPLETED_WINDOW_MS + 1);
  });

  it("preserves original completion time across post-completion done edits, notes, dispatches, and replans", () => {
    const originalDone = BASE - WINDOW_S - 120;
    const entries = [
      plan(0, ["step-a"]),
      status(1, "step-a", "started", { created_at: originalDone - 300 }),
      status(2, "step-a", "done", { created_at: originalDone }),
      journalEntry(3, {
        kind: "note",
        step: "step-a",
        created_at: BASE - 60,
        content: { body: "Follow-up note" },
      }),
      journalEntry(4, {
        kind: "dispatch",
        step: "step-a",
        created_at: BASE - 50,
        content: { session_id: "worker-1" },
      }),
      status(5, "step-a", "done", { created_at: BASE - 30 }),
      journalEntry(6, {
        kind: "plan",
        created_at: BASE - 10,
        content: {
          name: "Replanned",
          version: 2,
          source: "agent",
          steps: [
            { id: "step-a", name: "Step A renamed", goal: null, depends_on: [] },
            { id: "step-b", name: "Step B added", goal: null, depends_on: ["step-a"] },
          ],
        },
      }),
    ];
    const progress = stepProgress(planSteps(entries[6]!), entries, false);
    const map = reliableCompletedAtMap(progress, entries);
    expect(map.get("step-a")).toBe(originalDone);
  });

  it("omits reopened steps and restarts completion time when redone via started, queued, failed, or needs_input", () => {
    const oldDone = BASE - WINDOW_S - 3600;
    const redoStarted = BASE - 600;
    const redoQueued = BASE - 500;
    const redoFailed = BASE - 400;
    const redoInput = BASE - 300;
    const entries = [
      plan(0, ["reopened"], ["via-started"], ["via-queued"], ["via-failed"], ["via-input"]),
      status(1, "reopened", "done", { created_at: oldDone }),
      status(2, "reopened", "started", { created_at: BASE - 10 }),

      status(3, "via-started", "done", { created_at: oldDone }),
      status(4, "via-started", "started", { created_at: redoStarted - 20 }),
      status(5, "via-started", "done", { created_at: redoStarted }),
      status(6, "via-started", "done", { created_at: BASE - 10 }),

      status(7, "via-queued", "done", { created_at: oldDone }),
      status(8, "via-queued", "queued", { created_at: redoQueued - 20 }),
      status(9, "via-queued", "done", { created_at: redoQueued }),

      status(10, "via-failed", "done", { created_at: oldDone }),
      status(11, "via-failed", "failed", { created_at: redoFailed - 20 }),
      status(12, "via-failed", "done", { created_at: redoFailed }),

      status(13, "via-input", "done", { created_at: oldDone }),
      status(14, "via-input", "needs_input", { created_at: redoInput - 20 }),
      status(15, "via-input", "done", { created_at: redoInput }),
    ];
    const progress = stepProgress(planSteps(entries[0]!), entries, false);
    const map = reliableCompletedAtMap(progress, entries);

    expect(map.has("reopened")).toBe(false);
    expect(map.get("via-started")).toBe(redoStarted);
    expect(map.get("via-queued")).toBe(redoQueued);
    expect(map.get("via-failed")).toBe(redoFailed);
    expect(map.get("via-input")).toBe(redoInput);
  });

  it("isolates current run across plan_status and cleared plans", () => {
    const entries = [
      plan(0, ["step-a"]),
      status(1, "step-a", "done", { created_at: BASE - WINDOW_S - 100 }),
      journalEntry(2, {
        kind: "plan_status",
        created_at: BASE - 200,
        content: { status: "started" },
      }),
      plan(3, ["step-a"]),
      status(4, "step-a", "done", { created_at: BASE - 100 }),
      journalEntry(5, {
        kind: "plan",
        created_at: BASE - 90,
        content: { name: "", version: 3, source: "agent", steps: [], cleared: true },
      }),
      plan(6, ["step-a"]),
      status(7, "step-a", "done", { created_at: BASE - 50 }),
    ];
    const progress = stepProgress(planSteps(entries[6]!), entries, false);
    const map = reliableCompletedAtMap(progress, entries);
    expect(map.get("step-a")).toBe(BASE - 50);
  });

  it("omits native tasks, carried_from done streaks, and invalid timestamps while honoring non-carried completions", () => {
    const entries = [
      plan(
        0,
        ["carried-done"],
        ["carried-then-edited"],
        ["carried-wait-done"],
        ["carried-redone"],
        ["bad-ts"],
        ["bad-then-edit"],
      ),
      status(1, "carried-done", "done", {
        created_at: BASE - WINDOW_S - 100,
        content: {
          status: "done",
          text: "Copied",
          carried_from: { session_id: "old", wait_id: "w1" },
        },
      }),
      status(2, "carried-then-edited", "done", {
        created_at: BASE - WINDOW_S - 100,
        content: {
          status: "done",
          text: "Copied",
          carried_from: { session_id: "old", wait_id: "w2" },
        },
      }),
      status(3, "carried-then-edited", "done", { created_at: BASE - 100 }),
      status(4, "carried-wait-done", "needs_input", {
        created_at: BASE - WINDOW_S - 100,
        content: {
          status: "needs_input",
          text: "Wait",
          carried_from: { session_id: "old", wait_id: "w3" },
        },
      }),
      status(5, "carried-wait-done", "done", { created_at: BASE - 200 }),
      status(6, "carried-redone", "done", {
        created_at: BASE - WINDOW_S - 100,
        content: {
          status: "done",
          text: "Copied",
          carried_from: { session_id: "old", wait_id: "w4" },
        },
      }),
      status(7, "carried-redone", "started", { created_at: BASE - 180 }),
      status(8, "carried-redone", "done", { created_at: BASE - 150 }),
      status(9, "bad-ts", "done", { created_at: 0 }),
      status(10, "bad-then-edit", "done", { created_at: -5 }),
      status(11, "bad-then-edit", "done", { created_at: BASE - 50 }),
      journalEntry(12, {
        kind: "plan",
        created_at: BASE,
        content: {
          name: "N",
          version: 2,
          source: "agent",
          steps: [{ id: "nan-ts", name: "NaN", goal: null, depends_on: [] }],
        },
      }),
      status(13, "nan-ts", "done", { created_at: Number.NaN }),
    ];
    const allSteps = [...planSteps(entries[0]!), ...planSteps(entries[12]!)];
    const progress = [
      ...stepProgress(allSteps, entries, false),
      ...nativeTaskProgress(
        [{ id: "n1", content: "Native", status: "completed", activeForm: "" }],
        false,
      ),
    ];
    const map = reliableCompletedAtMap(progress, entries);
    expect(map.has("carried-done")).toBe(false);
    expect(map.has("carried-then-edited")).toBe(false);
    expect(map.get("carried-wait-done")).toBe(BASE - 200);
    expect(map.get("carried-redone")).toBe(BASE - 150);
    expect(map.has("bad-ts")).toBe(false);
    expect(map.has("bad-then-edit")).toBe(false);
    expect(map.has("nan-ts")).toBe(false);
    expect(map.has("n1")).toBe(false);

    const part = partitionCompletedByWindow(progress, map, BASE * 1000);
    expect(part.hiddenCompleted).toEqual([]);
    expect(part.visibleCompleted.map((item) => item.step.id)).toContain("n1");
    expect(part.visibleCompleted.map((item) => item.step.id)).toContain("carried-done");
  });

  it("stops backward traversal at unloaded position gaps when hasOlder is true", () => {
    const oldDone = BASE - WINDOW_S - 600;
    const recentEdit = BASE - 60;
    const entries = [
      status(1, "gapped", "done", { created_at: oldDone }),
      status(5, "gapped", "done", { created_at: recentEdit }),
      status(6, "gapped", "done", { created_at: BASE - 10 }),
      status(7, "single-old", "done", { created_at: oldDone }),
    ];
    const progress = stepProgress(
      [
        { id: "gapped", name: "Gapped", goal: null, depends_on: [] },
        { id: "single-old", name: "Single old", goal: null, depends_on: [] },
      ],
      entries,
      false,
    );

    expect(reliableCompletedAtMap(progress, entries, false).get("gapped")).toBe(oldDone);
    const pagedMap = reliableCompletedAtMap(progress, entries, true);
    expect(pagedMap.get("gapped")).toBe(recentEdit);
    expect(pagedMap.get("single-old")).toBe(oldDone);
  });

  it("stops backward traversal at scheduled_task_run_id boundaries without plan_status", () => {
    const oldDone = BASE - WINDOW_S - 600;
    const run2Done = BASE - 120;
    const run2Edit = BASE - 30;
    const entries = [
      plan(0, ["step-a"]),
      status(1, "step-a", "done", { created_at: oldDone, scheduled_task_run_id: "run-1" }),
      status(2, "step-a", "done", { created_at: run2Done, scheduled_task_run_id: "run-2" }),
      status(3, "step-a", "done", { created_at: run2Edit, scheduled_task_run_id: "run-2" }),
    ];
    const progress = stepProgress(planSteps(entries[0]!), entries, false);
    const map = reliableCompletedAtMap(progress, entries);
    expect(map.get("step-a")).toBe(run2Done);
  });
});
