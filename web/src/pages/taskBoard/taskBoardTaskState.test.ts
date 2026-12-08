import { describe, expect, it } from "vitest";
import type { BoardTask } from "./taskBoardData";
import { boardRouteState, routeActivityMoment, routeState } from "./taskBoardRouteModel";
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
      "the source reports running while the task waits on the user",
      open("reported-wait", {
        "omnigent.ai:sourceDisplay": { version: 1, state: "held" },
        "omnigent.ai:workedBy": [{ session: "s1", from }],
        "omnigent.ai:waiting": { on: "user" },
      }),
      "user",
      "waiting",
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
      "waiting on the user",
      open("wait", { "omnigent.ai:waiting": { on: "user" } }),
      "user",
      "waiting",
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
});
