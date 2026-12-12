import { describe, expect, it } from "vitest";
import type { BoardSchedule, BoardSession } from "./taskBoardNative";
import {
  buildNarrowTimelineModel,
  buildWideTimelineModel,
  formatTimelineHash,
  mergeOverviewWithSessions,
  parseTimelineHash,
  type OverviewClosedItem,
  type OverviewResponse,
  type OverviewTaskItem,
  type OverviewTimelineBucket,
} from "./taskBoardOverviewData";

const NOW = Date.parse("2026-12-09T12:00:00Z");

function sampleOverview(): OverviewResponse {
  const pastFrom = new Date(NOW - 24 * 3600_000).toISOString();
  const futureTo = new Date(NOW + 12 * 3600_000).toISOString();
  const makeBuckets = <T>(n: number, h: number): OverviewTimelineBucket<T>[] =>
    Array.from({ length: n }, (_, index) => ({
      index,
      from: new Date(NOW - 24 * 3600_000 + index * h * 3600_000).toISOString(),
      to: new Date(NOW - 24 * 3600_000 + (index + 1) * h * 3600_000).toISOString(),
      count: 0,
      items: [],
    }));
  const done6h = makeBuckets<OverviewClosedItem>(4, 6);
  done6h[1].count = 2;
  done6h[1].items = [
    {
      source: "src",
      uid: "d1",
      projectKey: "p1",
      groupId: "g1",
      key: "P-1",
      title: "Done 1",
      progress: "completed",
      closedAt: new Date(NOW - 15 * 3600_000).toISOString(),
    },
  ];
  done6h[3].count = 3;
  const started6h = makeBuckets<OverviewTaskItem>(4, 6);
  started6h[3].count = 1;

  const done2h = makeBuckets<OverviewClosedItem>(12, 2);
  done2h[4].count = 2;
  done2h[10].count = 3;
  const started3h = makeBuckets<OverviewTaskItem>(8, 3);
  started3h[7].count = 1;

  const future12hItems = Array.from({ length: 7 }, (_, i) => ({
    source: "src",
    uid: `f-${i}`,
    projectKey: "p1",
    groupId: "g1",
    key: `F-${i}`,
    title: `Future ${i}`,
    progress: "needs-action" as const,
    state: "todo" as const,
    scheduled: true,
    plannedAt: new Date(NOW + (i + 1) * 3600_000).toISOString(),
    liveSessions: [],
    workedSessions: [],
  }));
  const laterItems = Array.from({ length: 14 }, (_, i) => ({
    source: "src",
    uid: `l-${i}`,
    projectKey: "p1",
    groupId: "g1",
    key: `L-${i}`,
    title: `Later ${i}`,
    progress: "needs-action" as const,
    state: "todo" as const,
    scheduled: true,
    plannedAt: new Date(NOW + (24 + i) * 3600_000).toISOString(),
    laterKind: "planned" as const,
    liveSessions: [],
    workedSessions: [],
  }));

  return {
    asOf: new Date(NOW).toISOString(),
    project: null,
    tiles: {
      done24: 5,
      done24Projects: 2,
      now: 4,
      otherOpen: 9,
      shelved: 2,
      stalled: 2,
      waitingTasks: 1,
      runningTasks: 1,
    },
    waiting: {
      decide: [
        {
          source: "src",
          uid: "w1",
          projectKey: "p1",
          groupId: "g1",
          key: "W-1",
          title: "Pick strategy",
          progress: "in-process",
          state: "waiting",
          scheduled: false,
          plannedAt: null,
          waitingNote: "Choose A or B",
          at: new Date(NOW - 30 * 3600_000).toISOString(),
          stale: true,
          liveSessions: [],
          workedSessions: ["sess-ended"],
        },
      ],
      stalled: [
        {
          source: "src",
          uid: "st-real",
          projectKey: "p1",
          groupId: "g1",
          key: "S-1",
          title: "Truly stalled",
          progress: "in-process",
          state: "stalled",
          scheduled: false,
          plannedAt: null,
          at: new Date(NOW - 80 * 3600_000).toISOString(),
          liveSessions: [],
          workedSessions: ["sess-ended"],
        },
        {
          source: "src",
          uid: "st-live-session",
          projectKey: "p1",
          groupId: "g1",
          key: "S-2",
          title: "Actually has live session",
          progress: "in-process",
          state: "stalled",
          scheduled: false,
          plannedAt: null,
          at: new Date(NOW - 80 * 3600_000).toISOString(),
          liveSessions: [],
          workedSessions: ["sess-running"],
        },
      ],
    },
    now: { total: 4, items: [] },
    timeline: {
      pastFrom,
      now: new Date(NOW).toISOString(),
      futureTo,
      done24Total: 5,
      started24Total: 1,
      done6h,
      done2h,
      started6h,
      started3h,
      earlier: { count: 3, items: [] },
      future12h: { count: future12hItems.length, items: future12hItems },
      later: { count: laterItems.length, items: laterItems },
      unplannedTodo: { count: 4, items: [] },
      sourcesWithoutPlanned: [],
    },
    projects: [
      {
        key: "p1",
        name: "Alpha",
        now: 4,
        wait: 1,
        run: 1,
        rest: 5,
        open: 9,
        shelved: 1,
        done24: 5,
        stalled: 2,
      },
      {
        key: "p2",
        name: "Quiet Project",
        now: 0,
        wait: 0,
        run: 0,
        rest: 4,
        open: 4,
        shelved: 1,
        done24: 0,
        stalled: 0,
      },
    ],
  };
}

describe("overview timeline bucketing and session merge", () => {
  it("caps narrow timeline segments to at most 4 nodes and wide timeline to 6 future / 12 later", () => {
    const ov = sampleOverview();
    const narrow = buildNarrowTimelineModel(ov.timeline, NOW);
    expect(narrow.pastNodes).toHaveLength(2);
    expect(narrow.pastNodes.length).toBeLessThanOrEqual(4);
    expect(narrow.pastNodes[1]).toMatchObject({ doneCount: 3, startedCount: 1 });
    expect(narrow.futureShown.length).toBeLessThanOrEqual(4);
    expect(
      narrow.futureShown.reduce((sum, n) => sum + n.items.length, 0) + narrow.futureMoreCount,
    ).toBe(7);
    expect(narrow.laterShown).toHaveLength(4);
    expect(narrow.laterMoreCount).toBe(10);

    const wide = buildWideTimelineModel(ov.timeline, NOW);
    expect(wide.doneNodes).toHaveLength(2);
    expect(wide.startedNodes).toHaveLength(1);
    expect(wide.futureShown.length).toBeLessThanOrEqual(6);
    expect(
      wide.futureShown.reduce((sum, n) => sum + n.items.length, 0) + wide.futureMoreCount,
    ).toBe(7);
    expect(wide.laterShown).toHaveLength(12);
    expect(wide.laterMoreCount).toBe(2);
  });

  it("merges live sessions, splits waiting by kind, excludes stalled from wait count, and merges scheduled runs", () => {
    const ov = sampleOverview();
    const sessions: BoardSession[] = [
      {
        id: "sess-running",
        title: "Working session",
        status: "running",
        updated_at: Math.floor(NOW / 1000) - 60,
      },
      {
        id: "sess-card",
        title: "Needs card answer",
        status: "waiting",
        pending_approval_ids: ["e1"],
        pending_elicitations_count: 1,
        pending_elicitations: [
          {
            type: "elicitation_request",
            elicitation_id: "e1",
            params: { message: "Approve deploy?" },
          },
        ],
        updated_at: Math.floor(NOW / 1000) - 120,
      },
      {
        id: "sess-reply",
        title: "Needs reply",
        status: "idle",
        reply_state: "needs_reply",
        last_message_preview: "Should I proceed?",
        updated_at: Math.floor(NOW / 1000) - 180,
      },
    ];
    const schedules: BoardSchedule[] = [
      {
        id: "sch-1",
        name: "Nightly check",
        state: "active",
        next_run_at: new Date(NOW + 2 * 3600_000).toISOString(),
      },
    ];
    const merged = mergeOverviewWithSessions(ov, sessions, schedules, NOW);
    expect(merged.liveSessionCount).toBe(3);
    expect(merged.runningSessionCount).toBe(1);
    expect(merged.waitKinds.map((k) => [k.id, k.items.length, !!k.soft])).toEqual([
      ["card", 1, false],
      ["reply", 1, false],
      ["decide", 1, false],
      ["stall", 1, true], // st-live-session filtered out because sess-running is live!
    ]);
    expect(merged.waitCount).toBe(3);
    expect(merged.stalledCount).toBe(1);
    // Revived stalled task must also reconcile tiles, now, and project stats.
    expect(merged.overview.tiles.stalled).toBe(1);
    expect(merged.overview.tiles.runningTasks).toBe(2);
    expect(merged.overview.tiles.now).toBe(5);
    expect(merged.overview.projects.find((p) => p.key === "p1")?.stalled).toBe(1);
    expect(merged.timeline.future12h.items.some((i) => i.uid === "schedule:sch-1")).toBe(true);
    expect(merged.activeProjects.map((p) => p.key)).toEqual(["p1"]);
    expect(merged.quietProjects.map((p) => p.key)).toEqual(["p2"]);
  });

  it("counts actionable prompts per event, excludes offered-only sessions, and aligns schedules to API window", () => {
    const ov = sampleOverview();
    const sessions: BoardSession[] = [
      {
        id: "sess-multi",
        title: "Two questions",
        status: "waiting",
        pending_approval_ids: ["e1", "e2"],
        pending_elicitations_count: 2,
        pending_elicitations: [
          { type: "elicitation_request", elicitation_id: "e1", params: { message: "First?" } },
          { type: "elicitation_request", elicitation_id: "e2", params: { message: "Second?" } },
        ],
        updated_at: Math.floor(NOW / 1000) - 60,
      },
      {
        id: "sess-offered-only",
        title: "Offered elsewhere",
        status: "waiting",
        pending_approval_ids: ["e3"],
        pending_elicitations_count: 1,
        pending_elicitations: [
          {
            type: "elicitation_request",
            elicitation_id: "e3",
            params: {
              message: "Offered",
              triage: {
                offer_id: "o-1",
                root_session_id: "root-1",
                mode: "answer",
                state: "offered",
              },
            },
          },
        ],
        updated_at: Math.floor(NOW / 1000) - 30,
      },
    ];
    // Pass a skewed browser clock (+2h) while API now/futureTo remain anchored at NOW.
    const schedules: BoardSchedule[] = [
      {
        id: "sch-edge",
        name: "At +12h30m from API now",
        state: "active",
        next_run_at: new Date(NOW + 12.5 * 3600_000).toISOString(),
      },
    ];
    const merged = mergeOverviewWithSessions(ov, sessions, schedules, NOW + 2 * 3600_000);
    const cards = merged.waitKinds.find((k) => k.id === "card")!.items;
    expect(cards.map((c) => c.text)).toEqual(["First?", "Second?"]);
    expect(merged.waitCount).toBe(3); // 2 actionable prompts + 1 decide task; offered-only excluded
    // Schedule at API now + 12.5h must land in later (not future12h) despite skewed browser clock!
    expect(merged.timeline.future12h.items.some((i) => i.uid === "schedule:sch-edge")).toBe(false);
    expect(merged.timeline.later.items.some((i) => i.uid === "schedule:sch-edge")).toBe(true);
  });

  it("clusters equal-time and closely-spaced planned nodes so desktop pills never collide", () => {
    const ov = sampleOverview();
    const sameTime = new Date(NOW + 4 * 3600_000).toISOString();
    ov.timeline.future12h = {
      count: 4,
      items: [1, 2, 3, 4].map((idx) => ({
        source: "src",
        uid: `eq-${idx}`,
        projectKey: "p1",
        groupId: "g1",
        key: `EQ-${idx}`,
        title: `Same-time plan ${idx}`,
        progress: "needs-action",
        state: "todo",
        scheduled: true,
        plannedAt: sameTime,
        liveSessions: [],
        workedSessions: [],
      })),
    };
    const narrow = buildNarrowTimelineModel(ov.timeline, NOW);
    expect(narrow.futureShown).toHaveLength(1);
    expect(narrow.futureShown[0]!.items).toHaveLength(4);
    expect(narrow.futureMoreCount).toBe(0);

    const wide = buildWideTimelineModel(ov.timeline, NOW);
    expect(wide.futureShown).toHaveLength(1);
    expect(wide.futureShown[0]!.items).toHaveLength(4);
    expect(wide.futureMoreCount).toBe(0);

    // Three closely-spaced plans (5% apart in 12h) must never put two nodes within 16% on same row.
    ov.timeline.future12h = {
      count: 3,
      items: [0, 36, 72].map((mins, idx) => ({
        source: "src",
        uid: `near-${idx}`,
        projectKey: "p1",
        groupId: "g1",
        key: `NR-${idx}`,
        title: `Nearby plan ${idx}`,
        progress: "needs-action",
        state: "todo",
        scheduled: true,
        plannedAt: new Date(NOW + (120 + mins) * 60_000).toISOString(),
        liveSessions: [],
        workedSessions: [],
      })),
    };
    const narrowNear = buildNarrowTimelineModel(ov.timeline, NOW);
    for (let i = 0; i < narrowNear.futureShown.length; i++) {
      for (let j = i + 1; j < narrowNear.futureShown.length; j++) {
        const a = narrowNear.futureShown[i]!;
        const b = narrowNear.futureShown[j]!;
        if (a.row === b.row) {
          expect(Math.abs(a.xPct - b.xPct)).toBeGreaterThanOrEqual(56);
        }
      }
    }
    const totalShownItems = narrowNear.futureShown.reduce((s, n) => s + n.items.length, 0);
    expect(totalShownItems + narrowNear.futureMoreCount).toBe(3);
  });

  it("avoids double-counting revived stalled tasks already in Now and excludes placeholders from waitCount", () => {
    const ov = sampleOverview();
    // Simulate a capped now list (total=4, items=1) and a stalled task that is ALREADY inNow=true
    // (e.g. planned within 12h) so it is absent from the 1-item capped now.items.
    ov.tiles.now = 4;
    ov.tiles.waitingTasks = 250; // API decision total above 200 detail cap
    ov.now = { total: 4, items: [ov.waiting.decide[0]!] };
    ov.waiting.stalled = [
      {
        ...ov.waiting.stalled[0]!,
        uid: "st-already-now",
        inNow: true,
        workedSessions: ["sess-live"],
      },
    ];
    const sessions: BoardSession[] = [
      {
        id: "sess-live",
        title: "Live",
        status: "running",
        updated_at: Math.floor(NOW / 1000) - 10,
      },
      {
        id: "sess-placeholder",
        title: "Loading details",
        status: "waiting",
        pending_approval_ids: ["e-missing-payload"],
        pending_elicitations_count: 1,
        pending_elicitations: [],
        updated_at: Math.floor(NOW / 1000) - 20,
      },
    ];
    const merged = mergeOverviewWithSessions(ov, sessions, [], NOW);
    // Reviving an already-inNow stalled task must NOT inflate tiles.now or exceed detail cap!
    expect(merged.overview.tiles.now).toBe(4);
    expect(merged.overview.now.items).toHaveLength(1);
    // Placeholder prompt appears in card list, does NOT increment waitCount; decide uses tiles.waitingTasks (250).
    const cards = merged.waitKinds.find((k) => k.id === "card")!.items;
    expect(cards).toHaveLength(1);
    expect(cards[0]!.placeholder).toBe(true);
    expect(merged.waitCount).toBe(250);
  });

  it("parses and formats #tab=tl hash with optional scope", () => {
    expect(parseTimelineHash("#tab=tl")).toEqual({ active: true, scope: null });
    expect(parseTimelineHash("#tab=tl&scope=project%3Aproj-1")).toEqual({
      active: true,
      scope: "proj-1",
    });
    expect(parseTimelineHash("#tab=overview")).toEqual({ active: false, scope: null });
    expect(parseTimelineHash("")).toEqual({ active: false, scope: null });
    expect(formatTimelineHash(null)).toBe("#tab=tl");
    expect(formatTimelineHash("proj-1")).toBe("#tab=tl&scope=project%3Aproj-1");
    expect(parseTimelineHash(formatTimelineHash("parent:project", "series/blue"))).toEqual({
      active: true,
      scope: "parent:project",
      series: "series/blue",
    });
    expect(parseTimelineHash(formatTimelineHash("proj-1", ""))).toMatchObject({ series: "" });
  });
});
