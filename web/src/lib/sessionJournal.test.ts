import { describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import { journalEntry, journalPlan as plan } from "@/test/journalFixtures";
import {
  classifyLinkedSession,
  fetchJournalEntryPosition,
  currentPlan,
  failedUpstream,
  finishedTaskCount,
  hasAnyStepLink,
  isClearedPlan,
  isPlanComplete,
  isRestart,
  latestStatusText,
  mergeJournalEntries,
  nativeTaskProgress,
  pausedLabel,
  planGraphRevision,
  planName,
  planSteps,
  planTally,
  planWorkflowId,
  resolveStepLinks,
  sessionTaskList,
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
});
