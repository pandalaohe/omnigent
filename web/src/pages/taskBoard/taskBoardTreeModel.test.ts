import { describe, expect, it } from "vitest";
import type { BoardSession } from "./taskBoardNative";
import type { BoardTask } from "./taskBoardData";
import { DAY, HOUR } from "./taskBoardRouteData";
import {
  DONE_PAGE,
  DONE_TOP,
  PROJECT_DOING_CAP,
  PROJECT_FUTURE_CAP,
  buildHierarchyRows,
  buildProjectRightPane,
  buildSeriesRightPane,
  clipDisplayColumns,
  isTreeTaskNow,
  matchesTreeFilters,
  partitionTreeSeries,
  splitSeriesDone,
} from "./taskBoardTreeModel";

const NOW = Date.parse("2026-12-09T12:00:00Z");

function makeTask(uid: string, extra: Partial<BoardTask> = {}): BoardTask {
  return {
    uid,
    title: `Task ${uid}`,
    progress: "in-process",
    updated: new Date(NOW - 2 * HOUR).toISOString(),
    "omnigent.ai:source": "feed",
    "omnigent.ai:project": "proj-1",
    "omnigent.ai:group": { id: "SER1", name: "Series One" },
    ...extra,
  };
}

describe("clipDisplayColumns", () => {
  it("clips CJK and ASCII strings at 20 display columns", () => {
    expect(clipDisplayColumns("OMN-123456")).toBe("OMN-123456");
    expect(clipDisplayColumns("12345678901234567890")).toBe("12345678901234567890");
    expect(clipDisplayColumns("123456789012345678901")).toBe("1234567890123456789…");
    expect(clipDisplayColumns("一二三四五六七八九十")).toBe("一二三四五六七八九十");
    expect(clipDisplayColumns("一二三四五六七八九十一")).toBe("一二三四五六七八九…");
  });
});

describe("isTreeTaskNow", () => {
  it("includes active waiting notes and excludes stale notes from the Now window", () => {
    const liveOld = makeTask("live", {
      updated: new Date(NOW - 5 * DAY).toISOString(),
      "omnigent.ai:workedBy": [{ session: "s1", from: new Date(NOW - 5 * DAY).toISOString() }],
    });
    const waitOld = makeTask("wait", {
      updated: new Date(NOW - 5 * DAY).toISOString(),
      "omnigent.ai:waiting": { on: "user", note: "Decide" },
    });
    const waitActive = makeTask("wait-active", {
      updated: new Date(NOW - 5 * DAY).toISOString(),
      "omnigent.ai:waiting": { on: "user", since: new Date(NOW - HOUR).toISOString() },
    });
    const plannedSoon = makeTask("plan", {
      progress: "needs-action",
      updated: new Date(NOW - 5 * DAY).toISOString(),
      start: new Date(NOW + 6 * HOUR).toISOString(),
    });
    const plannedFar = makeTask("far", {
      progress: "needs-action",
      updated: new Date(NOW - 5 * DAY).toISOString(),
      start: new Date(NOW + 48 * HOUR).toISOString(),
    });
    const recent = makeTask("recent", { updated: new Date(NOW - 12 * HOUR).toISOString() });
    const stale = makeTask("stale", { updated: new Date(NOW - 48 * HOUR).toISOString() });
    const shelved = makeTask("shelved", { keywords: { shelved: true } });

    expect(isTreeTaskNow(liveOld, NOW)).toBe(true);
    expect(isTreeTaskNow(waitOld, NOW)).toBe(false);
    expect(isTreeTaskNow(waitActive, NOW)).toBe(true);
    expect(isTreeTaskNow(plannedSoon, NOW)).toBe(true);
    expect(isTreeTaskNow(plannedFar, NOW)).toBe(false);
    expect(isTreeTaskNow(recent, NOW)).toBe(true);
    expect(isTreeTaskNow(stale, NOW)).toBe(false);
    expect(isTreeTaskNow(shelved, NOW)).toBe(false);
  });
});

describe("buildProjectRightPane", () => {
  it("groups stopped-session tasks separately, caps doing at 4 and future at 3, and separates quiet series and shelved", () => {
    const sessionsById = new Map<string, BoardSession>([
      [
        "s-stopped",
        {
          id: "s-stopped",
          status: "idle",
          liveness: "stopped",
          host_online: true,
          runner_online: true,
        } as BoardSession,
      ],
    ]);
    const tasks: BoardTask[] = [
      makeTask("stop1", {
        "omnigent.ai:workedBy": [
          { session: "s-stopped", from: new Date(NOW - HOUR).toISOString() },
        ],
        "omnigent.ai:group": { id: "A", name: "Alpha" },
      }),
      ...Array.from({ length: 6 }, (_, i) =>
        makeTask(`d${i}`, {
          progress: "in-process",
          updated: new Date(NOW - (i + 1) * HOUR).toISOString(),
          "omnigent.ai:group": { id: "A", name: "Alpha" },
        }),
      ),
      ...Array.from({ length: 5 }, (_, i) =>
        makeTask(`f${i}`, {
          progress: "needs-action",
          updated: new Date(NOW - (i + 1) * HOUR).toISOString(),
          "omnigent.ai:group": { id: "A", name: "Alpha" },
        }),
      ),
      makeTask("rest-a", {
        progress: "in-process",
        updated: new Date(NOW - 5 * DAY).toISOString(),
        "omnigent.ai:group": { id: "A", name: "Alpha" },
      }),
      makeTask("quiet-b", {
        progress: "in-process",
        updated: new Date(NOW - 5 * DAY).toISOString(),
        "omnigent.ai:group": { id: "B", name: "Beta Quiet" },
      }),
      makeTask("shelf-1", {
        keywords: { shelved: true },
        "omnigent.ai:group": { id: "C", name: "Parked" },
      }),
    ];

    const pane = buildProjectRightPane(tasks, new Map(), NOW, sessionsById);
    expect(pane.stopped.map((t) => t.uid)).toEqual(["stop1"]);
    expect(pane.activeSeries).toHaveLength(1);
    const alpha = pane.activeSeries[0];
    expect(alpha.id).toBe("A");
    expect(alpha.doing).toHaveLength(PROJECT_DOING_CAP);
    expect(alpha.doingTotal).toBe(6);
    expect(alpha.doingMore).toBe(2);
    expect(alpha.future).toHaveLength(PROJECT_FUTURE_CAP);
    expect(alpha.futureTotal).toBe(5);
    expect(alpha.futureMore).toBe(2);
    expect(alpha.restCount).toBe(1);
    expect(pane.quietSeries.map((s) => s.id)).toEqual(["B"]);
    expect(pane.shelved.map((t) => t.uid)).toEqual(["shelf-1"]);
  });
});

describe("buildSeriesRightPane & splitSeriesDone", () => {
  it("splits doing into now vs rest and computes 10 / 18 pages / history hand-off for OMN 470 done", () => {
    const openTasks = [
      makeTask("now-1", { progress: "in-process", updated: new Date(NOW - HOUR).toISOString() }),
      makeTask("old-1", { progress: "in-process", updated: new Date(NOW - 4 * DAY).toISOString() }),
      makeTask("todo-1", {
        progress: "needs-action",
        updated: new Date(NOW - 4 * DAY).toISOString(),
      }),
      makeTask("sh-1", { keywords: { shelved: true } }),
    ];
    const pane = buildSeriesRightPane(openTasks, NOW);
    expect(pane.doingNow.map((t) => t.uid)).toEqual(["now-1"]);
    expect(pane.doingRest.map((t) => t.uid)).toEqual(["old-1"]);
    expect(pane.future.map((t) => t.uid)).toEqual(["todo-1"]);
    expect(pane.shelved.map((t) => t.uid)).toEqual(["sh-1"]);

    const initial10 = Array.from({ length: 10 }, (_, i) =>
      makeTask(`done-${i}`, {
        progress: "completed",
        progressUpdated: new Date(NOW - (i + 1) * HOUR).toISOString(),
      }),
    );
    const split = splitSeriesDone(initial10, { within7d: 28, within30d: 186, hasOlder: true }, NOW);
    expect(DONE_TOP).toBe(10);
    expect(DONE_PAGE).toBe(10);
    expect(split.top).toHaveLength(10);
    expect(split.earlierCount).toBe(176);
    expect(split.earlierPages).toBe(18);
    expect(split.earlierUsesInitialCursor).toBe(true);
    expect(split.hasOlder).toBe(true);
  });

  it("handles fewer than 10 items in last 7 days cleanly", () => {
    const initial = [
      ...Array.from({ length: 4 }, (_, i) =>
        makeTask(`d7-${i}`, {
          progress: "completed",
          progressUpdated: new Date(NOW - (i + 1) * DAY).toISOString(),
        }),
      ),
      ...Array.from({ length: 6 }, (_, i) =>
        makeTask(`d20-${i}`, {
          progress: "completed",
          progressUpdated: new Date(NOW - (10 + i) * DAY).toISOString(),
        }),
      ),
    ];
    const split = splitSeriesDone(initial, { within7d: 4, within30d: 24, hasOlder: false }, NOW);
    expect(split.top).toHaveLength(4);
    expect(split.earlierCount).toBe(20);
    expect(split.earlierPages).toBe(2);
    expect(split.earlierUsesInitialCursor).toBe(false);
    expect(split.hasOlder).toBe(false);
  });
});

describe("buildHierarchyRows & filters & partitionTreeSeries", () => {
  it("nests children under parents in place and filters by parent, host, and agent", () => {
    const parent = makeTask("p1", {
      "omnigent.ai:key": "PR-1",
      "omnigent.ai:workedBy": [
        { session: "s1", from: new Date(NOW - HOUR).toISOString(), host: "bench", agent: "codex" },
      ],
    });
    const child = makeTask("c1", {
      "omnigent.ai:key": "CH-1",
      relatedTo: { p1: { relation: { parent: true } } },
      "omnigent.ai:relatedTargets": { p1: { source: "feed", uid: "p1" } },
      "omnigent.ai:workedBy": [
        {
          session: "s2",
          from: new Date(NOW - HOUR).toISOString(),
          host: "office",
          agent: "claude",
        },
      ],
    });
    const other = makeTask("o1", { "omnigent.ai:key": "OT-1" });

    const { roots, childrenByParentId } = buildHierarchyRows([parent, child, other]);
    expect(roots.map((t) => t.uid)).toEqual(["p1", "o1"]);
    const parentId = JSON.stringify(["feed", "p1"]);
    expect(childrenByParentId.get(parentId)?.map((t) => t.uid)).toEqual(["c1"]);

    expect(matchesTreeFilters(child, { parent: parentId }, childrenByParentId, new Map())).toBe(
      true,
    );
    expect(matchesTreeFilters(other, { parent: parentId }, childrenByParentId, new Map())).toBe(
      false,
    );
    expect(matchesTreeFilters(parent, { host: "bench" }, childrenByParentId, new Map())).toBe(true);
    expect(matchesTreeFilters(child, { host: "bench" }, childrenByParentId, new Map())).toBe(false);
    expect(matchesTreeFilters(child, { agent: "claude" }, childrenByParentId, new Map())).toBe(
      true,
    );
  });

  it("partitions tree series into active, rest, and shelved-only", () => {
    const result = partitionTreeSeries(
      [
        { id: "A", name: "A", open: 3, activeOpen: 3, shelved: 0, now: 2, wait: 1, run: 1 },
        { id: "B", name: "B", open: 4, activeOpen: 4, shelved: 0, now: 0, wait: 0, run: 0 },
        { id: "C", name: "C", open: 2, activeOpen: 0, shelved: 2, now: 0, wait: 0, run: 0 },
      ],
      true,
    );
    expect(result.active.map((s) => s.id)).toEqual(["A"]);
    expect(result.rest.map((s) => s.id)).toEqual(["B"]);
    expect(result.shelvedOnly.map((s) => s.id)).toEqual(["C"]);
  });

  it("places active board_mark='shelved' rows in shelved and omits active 'closed' rows from panes", () => {
    const active = makeTask("t-act", { "omnigent.ai:group": { id: "S1", name: "S1" } });
    const markedShelved = makeTask("t-sh", { "omnigent.ai:group": { id: "S1", name: "S1" } });
    const markedClosed = makeTask("t-cl", { "omnigent.ai:group": { id: "S1", name: "S1" } });
    const marks = new Map([
      ["feed/t-sh", { board_mark: "shelved" as const, board_mark_active: true }],
      ["feed/t-cl", { board_mark: "closed" as const, board_mark_active: true }],
    ]);
    const proj = buildProjectRightPane(
      [active, markedShelved, markedClosed],
      new Map([["S1", "S1"]]),
      NOW,
      new Map(),
      marks,
    );
    expect(proj.doingCount).toBe(1);
    expect(proj.shelved.map((t) => t.uid)).toEqual(["t-sh"]);
    expect(proj.activeSeries[0]?.allDoing.map((t) => t.uid)).toEqual(["t-act"]);

    const ser = buildSeriesRightPane([active, markedShelved, markedClosed], NOW, new Map(), marks);
    expect(ser.doingCount).toBe(1);
    expect(ser.shelved.map((t) => t.uid)).toEqual(["t-sh"]);
    expect(ser.doingNow.map((t) => t.uid)).toEqual(["t-act"]);
  });
});
