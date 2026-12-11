import { describe, expect, it } from "vitest";
import type { BoardTask } from "./taskBoardData";
import {
  boardRouteState,
  isTaskScheduled,
  isTaskStalled,
  matchesRouteFilters,
  routeActivityMoment,
  routeEntries,
  routeState,
  taskPlannedMoment,
} from "./taskBoardRouteModel";
import snapshot from "./__fixtures__/boardStates20261208.json";

const from = "2026-12-08T01:00:00Z";
const to = "2026-12-08T05:00:00Z";
const open = (uid: string, extra: Partial<BoardTask> = {}): BoardTask => ({
  uid,
  title: uid,
  progress: "in-process",
  "omnigent.ai:source": "example",
  ...extra,
});

describe("task state: explicit lifecycle, activity from every linked session", () => {
  it.each<[string, BoardTask, string, string]>([
    ["in progress, nobody working", open("idle"), "held", "idle"],
    [
      "in progress, the only span ended",
      open("ended", { "omnigent.ai:workedBy": [{ session: "s1", from, to }] }),
      "held",
      "idle",
    ],
    [
      "in progress, a second linked session works",
      open("multi", {
        "omnigent.ai:workedBy": [
          { session: "s1", from, to },
          { session: "s2", from: to },
        ],
      }),
      "running",
      "running",
    ],
    [
      "the source says running but no session backs it",
      open("supplied", { "omnigent.ai:sourceDisplay": { version: 1, state: "running" } }),
      "held",
      "idle",
    ],
    [
      "the source reports in progress and idle",
      open("reported", { "omnigent.ai:sourceDisplay": { version: 1, state: "held" } }),
      "held",
      "idle",
    ],
    [
      "the source reports idle while a linked session works",
      open("reported-live", {
        "omnigent.ai:sourceDisplay": { version: 1, state: "held" },
        "omnigent.ai:workedBy": [{ session: "s1", from }],
      }),
      "running",
      "running",
    ],
    [
      "the source reports running while the task carries a waiting note",
      open("reported-wait", {
        "omnigent.ai:sourceDisplay": { version: 1, state: "held" },
        "omnigent.ai:workedBy": [{ session: "s1", from }],
        "omnigent.ai:waiting": { on: "user" },
      }),
      "running",
      "running",
    ],
    ["explicitly shelved", open("shelf", { keywords: { shelved: true } }), "shelved", "shelved"],
    [
      "shelved with a live span stays shelved",
      open("shelf-live", {
        keywords: { shelved: true },
        "omnigent.ai:workedBy": [{ session: "s1", from }],
      }),
      "shelved",
      "shelved",
    ],
    [
      "an undated recorded waiting note leaves the task idle",
      open("wait", { "omnigent.ai:waiting": { on: "user" } }),
      "held",
      "idle",
    ],
    ["not started", open("todo", { progress: "needs-action" }), "queued", "queued"],
    [
      "completed while marked shelved",
      open("closed", { progress: "completed", keywords: { shelved: true } }),
      "done",
      "done",
    ],
  ])("%s", (_, task, state, board) => {
    expect(routeState(task)).toBe(state);
    expect(boardRouteState(task)).toBe(board);
  });

  it("takes activity from the latest work span of any linked session", () => {
    const task = open("spans", {
      updated: "2026-12-07T00:00:00Z",
      "omnigent.ai:workedBy": [
        { session: "s1", from: "2026-12-07T01:00:00Z", to: "2026-12-07T02:00:00Z" },
        { session: "s2", from, to },
      ],
    });
    expect(routeActivityMoment(task)).toBe(Date.parse(to));
  });

  it("keeps a newer task update over older work spans", () => {
    const task = open("updated", {
      updated: "2026-12-08T09:00:00Z",
      "omnigent.ai:workedBy": [{ session: "s1", from, to }],
    });
    expect(routeActivityMoment(task)).toBe(Date.parse("2026-12-08T09:00:00Z"));
  });

  it("keeps a native task's newer edit over its older progress change", () => {
    const task = open("native", {
      progressUpdated: "2026-12-08T02:00:00Z",
      updated: "2026-12-08T09:00:00Z",
    });
    expect(routeActivityMoment(task)).toBe(Date.parse("2026-12-08T09:00:00Z"));
  });

  it("shows no idle in-progress task of the 2026-12-08 board as shelved", () => {
    const tasks = snapshot.tasks as BoardTask[];
    const shelved = tasks.filter((task) => boardRouteState(task) === "shelved");
    const explicit = tasks.filter((task) => task.keywords?.shelved);
    const idle = tasks.filter((task) => boardRouteState(task) === "idle");
    expect(shelved.map((task) => task.uid)).toEqual(explicit.map((task) => task.uid));
    expect(idle.length).toBeGreaterThan(0);
    expect(idle.every((task) => task.progress === "in-process" && !task.keywords?.shelved)).toBe(
      true,
    );
  });

  it("marks idle in-progress tasks as stalled after 72h without activity", () => {
    const now = Date.parse("2026-12-09T12:00:00Z");
    const recentIdle = open("idle-71h", {
      updated: "2026-12-06T13:00:00Z", // 71h ago
    });
    const stalledTask = open("stalled-73h", {
      updated: "2026-12-06T11:00:00Z", // 73h ago
    });
    const spanSaved = open("span-saved", {
      updated: "2026-12-05T00:00:00Z",
      "omnigent.ai:workedBy": [
        { session: "s1", from: "2026-12-08T10:00:00Z", to: "2026-12-08T12:00:00Z" },
      ],
    });
    const liveTask = open("live-old", {
      updated: "2026-12-01T00:00:00Z",
      "omnigent.ai:workedBy": [{ session: "s1", from: "2026-12-01T00:00:00Z" }],
    });
    const shelvedOld = open("shelved-old", {
      updated: "2026-12-01T00:00:00Z",
      keywords: { shelved: true },
    });

    expect(isTaskStalled(recentIdle, now)).toBe(false);
    expect(boardRouteState(recentIdle, now)).toBe("idle");
    expect(isTaskStalled(stalledTask, now)).toBe(true);
    expect(boardRouteState(stalledTask, now)).toBe("stalled");
    expect(isTaskStalled(spanSaved, now)).toBe(false);
    expect(boardRouteState(spanSaved, now)).toBe("idle");
    expect(isTaskStalled(liveTask, now)).toBe(false);
    expect(boardRouteState(liveTask, now)).toBe("running");
    expect(isTaskStalled(shelvedOld, now)).toBe(false);
    expect(boardRouteState(shelvedOld, now)).toBe("shelved");
  });

  it("detects scheduled tasks from K3/native start and due in timeZone", () => {
    const now = Date.parse("2026-12-09T12:00:00Z");
    const shanghaiFuture = open("planned-sh", {
      progress: "needs-action",
      start: "2026-12-09T23:00:00",
      timeZone: "Asia/Shanghai", // 15:00Z = +3h
    });
    const startedWithFutureDue = open("due-future", {
      start: "2026-12-08T08:00:00",
      due: "2026-12-09T18:00:00",
      timeZone: "UTC",
    });
    const pastOnly = open("past-only", {
      start: "2026-12-08T08:00:00",
      due: "2026-12-09T10:00:00",
      timeZone: "UTC",
    });
    const closedFuture = open("closed-future", {
      progress: "completed",
      due: "2026-12-10T10:00:00",
      timeZone: "UTC",
    });

    expect(isTaskScheduled(shanghaiFuture, now)).toBe(true);
    expect(taskPlannedMoment(shanghaiFuture, now)).toBe(Date.parse("2026-12-09T15:00:00Z"));
    expect(isTaskScheduled(startedWithFutureDue, now)).toBe(true);
    expect(taskPlannedMoment(startedWithFutureDue, now)).toBe(Date.parse("2026-12-09T18:00:00Z"));
    expect(isTaskScheduled(pastOnly, now)).toBe(false);
    expect(taskPlannedMoment(pastOnly, now)).toBeUndefined();
    expect(isTaskScheduled(closedFuture, now)).toBe(false);
  });

  it("wires stalled filter and persisted project key in Tasks view model", () => {
    const now = Date.parse("2026-12-09T12:00:00Z");
    const stalled = open("stalled-filter", {
      updated: "2026-12-05T10:00:00Z",
      "omnigent.ai:project": "proj-assigned",
    });
    const recent = open("recent-filter", {
      updated: "2026-12-09T10:00:00Z",
      "omnigent.ai:project": "src:reported",
    });
    const entries = routeEntries(
      [
        {
          id: "g1",
          source: "example",
          name: "Group 1",
          badge: "G1",
          color: "#2563eb",
          tasks: [stalled, recent],
        },
      ],
      new Map(),
    );
    expect(entries.map((e) => e.project)).toEqual(["proj-assigned", "src:reported"]);
    const stalledOnly = entries.filter((e) =>
      matchesRouteFilters(e, { state: "stalled" }, new Set(), now),
    );
    expect(stalledOnly.map((e) => e.task.uid)).toEqual(["stalled-filter"]);
    const byProject = entries.filter((e) =>
      matchesRouteFilters(e, { project: "src:reported" }, new Set(), now),
    );
    expect(byProject.map((e) => e.task.uid)).toEqual(["recent-filter"]);
  });
});
