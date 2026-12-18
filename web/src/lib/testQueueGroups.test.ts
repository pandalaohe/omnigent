import { describe, expect, it } from "vitest";
import type { TestEnvironment, TestRun } from "@/lib/testEnvironmentsApi";
import { summarizeTestEnvironments } from "@/lib/testQueueGroups";

function run(overrides: Partial<TestRun> & Pick<TestRun, "id" | "status">): TestRun {
  return {
    label: overrides.id,
    rank: null,
    started_at: null,
    task: null,
    session: null,
    link: null,
    group: null,
    ...overrides,
  };
}

function environment(overrides: Partial<TestEnvironment>): TestEnvironment {
  return {
    id: "fn",
    label: "fn",
    state: "live",
    reported_at: "2026-12-18T10:45:00Z",
    running: 0,
    queued: 0,
    runs: [],
    ...overrides,
  };
}

describe("summarizeTestEnvironments", () => {
  it("keeps one row per submission group and orders running groups by start, then queued groups by rank", () => {
    const fn = environment({
      runs: [
        run({
          id: "g1-r1",
          status: "running",
          started_at: "2026-12-18T10:33:00Z",
          task: "T-2041",
          group: { id: "g1", label: "fn gate 2545 · related tests" },
        }),
        run({
          id: "g1-r2",
          status: "running",
          started_at: "2026-12-18T10:35:00Z",
          task: "T-2041",
          group: { id: "g1", label: "fn gate 2545 · related tests" },
        }),
        run({
          id: "g1-q1",
          status: "queued",
          rank: 1,
          task: "T-2041",
          group: { id: "g1", label: "fn gate 2545 · related tests" },
        }),
        run({
          id: "g1-q2",
          status: "queued",
          rank: 2,
          task: "T-2041",
          group: { id: "g1", label: "fn gate 2545 · related tests" },
        }),
        run({
          id: "g2-r1",
          status: "running",
          started_at: "2026-12-18T10:41:00Z",
          task: "T-2042",
          group: { id: "g2", label: "fn gate 2546 · inner tests" },
        }),
        run({
          id: "g2-q1",
          status: "queued",
          rank: 53,
          task: "T-2042",
          group: { id: "g2", label: "fn gate 2546 · inner tests" },
        }),
        run({
          id: "g3-q1",
          status: "queued",
          rank: 102,
          task: "T-2043",
          group: { id: "g3", label: "fn gate 2547 · db lanes" },
        }),
        run({
          id: "g3-q2",
          status: "queued",
          rank: 101,
          task: "T-2043",
          group: { id: "g3", label: "fn gate 2547 · db lanes" },
        }),
      ],
    });
    const hds = environment({
      id: "hds",
      label: "hds",
      runs: [
        run({
          id: "hds-r1",
          status: "running",
          started_at: "2026-12-18T10:44:00Z",
          task: "T-2038",
          group: { id: "win", label: "Windows rehearsal" },
        }),
      ],
    });
    const stale = environment({
      id: "old",
      label: "old",
      state: "stale",
      reported_at: "2026-12-18T10:12:00Z",
      running: 5,
      queued: 5,
      runs: [
        run({
          id: "old-r1",
          status: "running",
          started_at: "2026-12-18T09:00:00Z",
          group: { id: "old", label: "old group" },
        }),
      ],
    });

    const summary = summarizeTestEnvironments([fn, hds, stale]);

    expect(summary.liveEnvironments.map((entry) => entry.id)).toEqual(["fn", "hds"]);
    expect(summary.staleEnvironments.map((entry) => entry.id)).toEqual(["old"]);
    expect(summary.totalGroups).toBe(4);
    expect(summary.totalShards).toBe(9);
    expect(summary.runningGroupCount).toBe(3);
    expect(summary.waitingGroupCount).toBe(1);
    expect(summary.groups.map((group) => group.label)).toEqual([
      "fn gate 2545 · related tests",
      "fn gate 2546 · inner tests",
      "Windows rehearsal",
      "fn gate 2547 · db lanes",
    ]);
    expect(summary.groups.map((group) => group.runningCount)).toEqual([2, 1, 1, 0]);
    expect(summary.groups.map((group) => group.queuedCount)).toEqual([2, 1, 0, 2]);
    expect(summary.groups[0]?.firstQueuedRank).toBe(1);
    expect(summary.groups[1]?.firstQueuedRank).toBe(53);
    expect(summary.groups[3]?.firstQueuedRank).toBe(101);
    expect(summary.groups[0]?.oldestStartMs).toBe(Date.parse("2026-12-18T10:33:00Z"));
    expect(summary.groups[0]?.task).toBe("T-2041");
    expect(summary.groups[3]?.task).toBe("T-2043");
    expect(summary.groups.every((group) => group.members.length <= 4)).toBe(true);
  });

  it("falls back from task to link to label until group arrives", () => {
    const summary = summarizeTestEnvironments([
      environment({
        runs: [
          run({
            id: "a1",
            status: "queued",
            rank: 1,
            task: "T-1",
            link: { label: "Gate Alpha", url: "https://example.test/g1" },
            group: { id: "gate-a", label: "Group Alpha" },
          }),
          run({
            id: "a2",
            status: "queued",
            rank: 2,
            task: "T-1",
            link: { label: "Gate Alpha", url: "https://example.test/g1" },
            group: { id: "gate-a", label: "Group Alpha" },
          }),
          run({
            id: "b1",
            status: "queued",
            rank: 3,
            task: "T-2",
            link: { label: "Gate Beta", url: "https://example.test/g2" },
          }),
          run({
            id: "b2",
            status: "queued",
            rank: 4,
            task: "T-2",
          }),
          run({
            id: "c1",
            status: "queued",
            rank: 5,
            link: { label: "Gate Gamma", url: "https://example.test/g3" },
          }),
          run({
            id: "c2",
            status: "queued",
            rank: 6,
            link: { label: "Gate Gamma", url: "https://example.test/g3" },
          }),
          run({
            id: "d1",
            status: "queued",
            rank: 7,
            label: "standalone label",
          }),
          run({
            id: "d2",
            status: "queued",
            rank: 8,
            label: "standalone label",
          }),
        ],
      }),
    ]);

    expect(summary.groups).toHaveLength(4);
    expect(summary.groups.map((group) => group.label)).toEqual([
      "Group Alpha",
      "Gate Beta",
      "Gate Gamma",
      "standalone label",
    ]);
    expect(summary.groups.map((group) => group.members.length)).toEqual([2, 2, 2, 2]);
  });

  it("keeps a group with running shards in the running part even when it also has queued shards", () => {
    const summary = summarizeTestEnvironments([
      environment({
        runs: [
          run({
            id: "waiting",
            status: "queued",
            rank: 1,
            task: "waiting-task",
          }),
          run({
            id: "running",
            status: "running",
            started_at: "2026-12-18T10:00:00Z",
            task: "running-task",
          }),
          run({
            id: "running-q",
            status: "queued",
            rank: 50,
            task: "running-task",
          }),
        ],
      }),
    ]);

    expect(summary.groups.map((group) => group.label)).toEqual(["running-task", "waiting-task"]);
    expect(summary.groups.map((group) => group.runningCount)).toEqual([1, 0]);
    expect(summary.runningGroupCount).toBe(1);
    expect(summary.waitingGroupCount).toBe(1);
    expect(summary.totalGroups).toBe(2);
    expect(summary.totalShards).toBe(3);
  });
});
