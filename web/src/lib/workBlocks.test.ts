import { describe, expect, it } from "vitest";
import { stepProgress, type JournalEntry } from "./sessionJournal";
import { boardWorkLink, currentWorkProgress, groupedSteps, olderCompletion } from "./workBlocks";

const now = 1_800_000_000;
const steps = ["a", "b", "c"].map((id) => ({
  id,
  name: id,
  goal: null,
  depends_on: id === "b" ? ["a"] : [],
}));
const completed: JournalEntry = {
  id: "status",
  position: 1,
  created_at: now - 48 * 3600,
  step: "a",
  scheduled_task_run_id: null,
  author: { type: "agent" },
  kind: "status",
  content: { status: "done", text: "Built" },
};
const progress = stepProgress(steps, [completed], false);

describe("Work groups", () => {
  it("assigns each primary step once and keeps ungrouped rows", () => {
    const { groups, ungrouped } = groupedSteps(
      [
        { block_id: "one", title: "Build", kind: "delivery", steps: ["b", "a"] },
        { block_id: "two", title: "Check", kind: "delivery", steps: ["b"] },
      ],
      progress,
    );
    expect(groups.map((g) => g.rows.map((r) => r.step.id))).toEqual([["b", "a"], []]);
    expect(ungrouped.map((r) => r.step.id)).toEqual(["c"]);
    expect(groups[0].rows[0].step.depends_on).toEqual(["a"]);
  });
  it("retains exactly 48 hours, including across timezone changes", () => {
    expect(olderCompletion(progress[0], now)).toBe(false);
    expect(olderCompletion(progress[0], now + 1)).toBe(true);
    expect(olderCompletion(progress[1], now + 1)).toBe(false);
  });
  it("keeps changed inputs out of progress while retaining history", () => {
    const plan: JournalEntry = {
      ...completed,
      kind: "plan",
      position: 2,
      step: null,
      content: { work_since: { a: 2 } },
    };
    const updated = currentWorkProgress(plan, progress);
    expect(updated[0].state).toBe("ready");
    expect(updated[1].state).toBe("waiting");
    expect(progress[0].state).toBe("done");
  });
  it("routes by session, lineage and block rather than numbering", () => {
    const url = new URL(boardWorkLink("session", "lineage", "group"), "https://example.com");
    expect(url.searchParams.get("detail")).toBe("session:session");
    expect(url.searchParams.get("block")).toBe("group");
    expect(url.hash).toBe("#tab=sessions");
  });
});
