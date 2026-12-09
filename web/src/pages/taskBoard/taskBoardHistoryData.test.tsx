import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { historyCards, historySort, accountTotals, DAY } from "./taskBoardHistoryData";
import { TaskBoardToday } from "./TaskBoardToday";
import { TaskBoardHistoryChart } from "./TaskBoardHistoryChart";
import { activityMoney } from "./TaskBoardActivityParts";
import type { BoardTask } from "./taskBoardData";
import type { SourceCache } from "./taskBoardSnapshotData";

const fetcher = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", () => ({ authenticatedFetch: fetcher }));

const now = Date.parse("2026-11-12T12:00:00Z");
const task = (uid: string, source = "engineering"): BoardTask => ({
  uid,
  title: uid,
  "omnigent.ai:source": source,
  progress: "completed",
  "omnigent.ai:sourceDisplay": {
    version: 1,
    identity: { key: uid, label: uid, groupId: "group", groupLabel: "A group" },
    historyState: {
      first: new Date(now - 2 * DAY).toISOString(),
      last: new Date(now).toISOString(),
      end: new Date(now).toISOString(),
      outcome: "completed",
      active: false,
      pinned: false,
      future: false,
    },
    intervals: [
      {
        id: "span",
        from: new Date(now - 2 * 3600000).toISOString(),
        to: new Date(now - 3600000).toISOString(),
        agentId: "codex",
        origin: "event",
        cost: { amount: 12, kind: "estimate" },
      },
    ],
  },
});
const cache = (tasks: BoardTask[] = []): SourceCache => ({
  pin: { sourceGeneration: "g", id: "snap", asOf: null, phase: "published" },
  display: { version: 1, asOf: new Date(now).toISOString(), timeZone: "UTC" },
  tasks,
  history: [],
});
afterEach(() => {
  cleanup();
  fetcher.mockReset();
});

it("freezes open intervals at their source observation time", () => {
  const value = task("Frozen");
  value["omnigent.ai:sourceDisplay"]!.intervals![0].to = null;
  const c = cache([value]);
  c.display.asOf = new Date(now - 3600000).toISOString();
  const first = historyCards([value], [], now, { engineering: c });
  const later = historyCards([value], [], now + 2 * 3600000, { engineering: c });
  expect(first[0].seconds).toBe(3600);
  expect(later[0].seconds).toBe(first[0].seconds);
});

it.each([365, 1825])("propagates an unknown account day inside a %s-day chart bucket", (days) => {
  const from = new Date(2026, 10, 12).getTime() - days * DAY;
  const view = render(
    <TaskBoardHistoryChart
      cards={[]}
      counts={[]}
      accounts={
        new Map([
          ["2026-11-10", 5],
          ["2026-11-11", null],
        ])
      }
      from={from}
      to={now}
      now={now}
      historyStart={from}
      capped={false}
      sourceColors={new Map()}
      selectedSources={[]}
      onSource={() => {}}
      onRange={vi.fn()}
    />,
  );
  const title = [...view.container.querySelectorAll(".r-hit title")].find(
    (el) => el.textContent?.includes("2026-11-09") || el.textContent?.includes("2026-11-01"),
  );
  expect(title).toBeTruthy();
  expect(title!.textContent).not.toContain("$5");
  expect(view.container.querySelector(".r-cost")).toBeNull();
});

it("uses two money decimals around magnitude boundaries", () => {
  expect([0, 9.999, 10, 99.999, 100, 999.999, 1000, 1234.56].map(activityMoney)).toEqual([
    "$0.00",
    "$10.00",
    "$10.00",
    "$100.00",
    "$100.00",
    "$1,000.00",
    "$1,000.00",
    "$1,234.56",
  ]);
});

it("keeps pinned/future cards out, includes stale unclosed cards, and prefers native session cost endpoints", () => {
  const a = task("closed"),
    b = task("pinned"),
    c = task("future"),
    d = task("stale");
  b["omnigent.ai:sourceDisplay"]!.historyState!.pinned = true;
  c["omnigent.ai:sourceDisplay"]!.historyState!.future = true;
  d.progress = "needs-action";
  delete d["omnigent.ai:sourceDisplay"]!.historyState!.end;
  d["omnigent.ai:sourceDisplay"]!.historyState!.last = new Date(now - 2 * DAY).toISOString();
  a["omnigent.ai:sourceDisplay"]!.sessions = [
    {
      id: "session",
      task: { source: "engineering", uid: "closed" },
      agentId: "pi",
      role: "root",
      label: "Pi",
      title: "Work",
      status: "running",
      createdAt: new Date(now - 7200000).toISOString(),
      lastActivityAt: new Date(now - 3600000).toISOString(),
      cost: { amount: null, kind: "estimate" },
    },
  ];
  const cards = historyCards(
    [a, b, c, d],
    [{ id: "session", status: "idle", updated_at: now / 1000 - 600, ended_at: now / 1000 - 1200 }],
    now,
  );
  expect(cards.map((card) => card.task.uid)).toEqual(["closed", "stale"]);
  expect(cards[0].nodes[0].to).toBe(now - 1200000);
  expect(cards[0].usd).toBeNull();
  expect(cards[1].usd).toBe(12);
  expect([...cards].sort(historySort("cost"))[0].id).toBe(cards[1].id);
});
it("deduplicates authoritative account days and preserves conflicts as unknown", () => {
  const a = cache();
  a.display.accounts = [
    {
      ref: { namespace: "team", id: "a" },
      label: "Shared",
      authoritySource: "engineering",
      timeZone: "UTC",
    },
  ];
  a.display.accountDays = ["one", "replay"].map((id) => ({
    id,
    account: { namespace: "team", id: "a" },
    date: "2026-11-12",
    amount: 5,
    kind: "estimate",
    sourceLabel: "Meter",
  }));
  expect(
    [...accountTotals({ engineering: a }, "2026-11-12", "2026-11-12").values()][0].amount,
  ).toBe(5);
  a.display.accountDays[1].amount = 7;
  expect(
    [...accountTotals({ engineering: a }, "2026-11-12", "2026-11-12").values()][0].amount,
  ).toBeNull();
});
it("deduplicates commits by source and id and chooses only typed releases", () => {
  const a = task("A"),
    b = task("B"),
    commit = {
      id: "shared",
      sha: "abcdef",
      subject: "Release is a subject",
      at: new Date(now).toISOString(),
    };
  a["omnigent.ai:sourceDisplay"]!.commits = [commit];
  b["omnigent.ai:sourceDisplay"]!.commits = [commit];
  const c = cache([a, b]);
  c.display.releases = [
    { id: "1", source: "engineering", name: "v2", publishedAt: new Date(now).toISOString() },
  ];
  render(
    <TaskBoardToday
      tasks={[a, b]}
      sessions={[]}
      caches={{ engineering: c }}
      now={now}
      onSelect={vi.fn()}
    />,
  );
  expect(screen.getByText("v2")).toBeTruthy();
  expect(screen.getByText("Task-linked commits")).toBeTruthy();
  expect(
    screen.getByTitle(
      "Only commits attached to supplied tasks; excludes repository commits without a task link.",
    ),
  ).toBeTruthy();
  expect(
    within(screen.getByText("Landed today").closest("section")!).getByText("1", { selector: "b" }),
  ).toBeTruthy();
});

it("keeps native sessions without a supplied task in the Today worker totals", () => {
  render(
    <TaskBoardToday
      tasks={[]}
      sessions={[
        {
          id: "independent",
          agent_id: "codex",
          status: "running",
          updated_at: now / 1000,
          total_cost_usd: 3,
        },
      ]}
      caches={{}}
      now={now}
      onSelect={vi.fn()}
    />,
  );
  expect(screen.getByText("Codex", { selector: "b" })).toBeTruthy();
  expect(screen.getByText(/1 sessions, 1 open/)).toBeTruthy();
  expect(screen.getByText(/\$3\.00/)).toBeTruthy();
});

it("keeps a current failing receipt ahead of recovered or hidden-host failures at the eleven-row limit", () => {
  const at = new Date(now).toISOString(),
    old = new Date(now - DAY).toISOString();
  const values = Array.from({ length: 11 }, (_, i) => {
    const value = task(`Recovered ${i}`);
    value["omnigent.ai:sourceDisplay"]!.historyState!.active = true;
    value["omnigent.ai:sourceDisplay"]!.lastActivity = at;
    value["omnigent.ai:sourceDisplay"]!.checks = [
      { id: "old", host: "visible", at: old, verdict: "failed", count: 1 },
      { id: "latest", host: "visible", at, verdict: "passed", count: 2 },
      { id: "hidden", host: "hidden", at, verdict: "failed", count: 1 },
    ];
    return value;
  });
  const current = task("Current failure");
  current["omnigent.ai:sourceDisplay"]!.historyState!.active = true;
  current["omnigent.ai:sourceDisplay"]!.lastActivity = old;
  current["omnigent.ai:sourceDisplay"]!.checks = [
    { id: "bad", host: "visible", at, verdict: "failed", count: 1 },
  ];
  const c = cache(values);
  c.display.checkHosts = ["visible", "other"];
  const { container } = render(
    <TaskBoardToday
      tasks={[...values, current]}
      sessions={[]}
      caches={{ engineering: c }}
      now={now}
      onSelect={vi.fn()}
    />,
  );
  const rows = container.querySelectorAll(".td-rcp tbody tr");
  expect(rows).toHaveLength(11);
  expect(rows[0].textContent).toContain("Current failure");
  expect(rows[0].querySelector(".v-failed")).toBeTruthy();
  expect(rows[1].querySelector(".v-passed")).toBeTruthy();
});

it("shows Today task keys and uses the same account color for its mark and bar, with the cost explanation on the estimate", () => {
  const value = task("Title");
  value["omnigent.ai:sourceDisplay"]!.identity!.key = "ENG-123";
  const c = cache([value]);
  c.display.accounts = [
    {
      ref: { namespace: "team", id: "one" },
      label: "Example account",
      authoritySource: "engineering",
      timeZone: "UTC",
    },
  ];
  c.display.accountDays = [
    {
      id: "day",
      account: { namespace: "team", id: "one" },
      date: "2026-11-12",
      amount: 2.345,
      kind: "estimate",
      sourceLabel: "Meter",
    },
  ];
  const { container } = render(
    <TaskBoardToday
      tasks={[value]}
      sessions={[]}
      caches={{ engineering: c }}
      now={now}
      onSelect={vi.fn()}
    />,
  );
  expect(container.querySelector(".td-x code")?.textContent).toBe("ENG-123");
  const account = container.querySelector(".td-h")!;
  expect((account.querySelector(".td-bar u") as HTMLElement).style.background).toBe(
    (account.querySelector(".tb-identity-mark") as HTMLElement).style.background,
  );
  expect(container.querySelector(".td-foot")).toBeNull();
  expect(container.querySelector(".td-res h3 em")?.getAttribute("title")).toContain(
    "API price estimates",
  );
});
