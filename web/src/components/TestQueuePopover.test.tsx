import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { TestQueuePopover } from "@/components/TestQueuePopover";
import type { TestEnvironmentsState } from "@/hooks/useTestEnvironments";
import type { TestEnvironment, TestRun } from "@/lib/testEnvironmentsApi";

const nowMs = Date.parse("2026-12-18T10:45:00Z");

function makeRun(
  id: string,
  status: TestRun["status"],
  options: {
    rank?: number;
    startedAt?: string;
    task?: string;
    group?: TestRun["group"];
  } = {},
): TestRun {
  return {
    id,
    label: `${id} shard`,
    status,
    rank: options.rank ?? null,
    started_at: options.startedAt ?? null,
    task: options.task ?? null,
    session: null,
    link: null,
    group: options.group ?? null,
  };
}

function busyState(): TestEnvironmentsState {
  const running = (id: string, startedAt: string, task: string, group: TestRun["group"]) =>
    makeRun(id, "running", { startedAt, task, group });
  const queued = (id: string, rank: number, task: string, group: TestRun["group"]) =>
    makeRun(id, "queued", { rank, task, group });
  const g1 = { id: "gate-2545", label: "fn gate 2545 · related tests" };
  const g2 = { id: "gate-2546", label: "fn gate 2546 · inner tests" };
  const g3 = { id: "gate-2547", label: "fn gate 2547 · db lanes" };
  const hds = { id: "rehearsal", label: "Windows rehearsal" };
  const fnRuns: TestRun[] = [
    ...Array.from({ length: 8 }, (_, index) =>
      running(
        `g1-r${String(index)}`,
        new Date(Date.parse("2026-12-18T10:33:00Z") + index * 60_000).toISOString(),
        "T-2041",
        g1,
      ),
    ),
    ...Array.from({ length: 52 }, (_, index) =>
      queued(`g1-q${String(index)}`, index + 1, "T-2041", g1),
    ),
    ...Array.from({ length: 4 }, (_, index) =>
      running(
        `g2-r${String(index)}`,
        new Date(Date.parse("2026-12-18T10:41:00Z") + index * 60_000).toISOString(),
        "T-2042",
        g2,
      ),
    ),
    ...Array.from({ length: 48 }, (_, index) =>
      queued(`g2-q${String(index)}`, index + 53, "T-2042", g2),
    ),
    ...Array.from({ length: 40 }, (_, index) =>
      queued(`g3-q${String(index)}`, index + 101, "T-2043", g3),
    ),
  ];
  const environments: TestEnvironment[] = [
    {
      id: "fn",
      label: "fn",
      state: "live",
      reported_at: "2026-12-18T10:45:00Z",
      running: 12,
      queued: 140,
      runs: fnRuns,
    },
    {
      id: "hds",
      label: "hds",
      state: "live",
      reported_at: "2026-12-18T10:45:00Z",
      running: 1,
      queued: 0,
      runs: [running("hds-r0", "2026-12-18T10:44:00Z", "T-2038", hds)],
    },
  ];
  return { environments, isLoading: false, error: null, updatedAt: nowMs };
}

function openPopover(): HTMLElement {
  fireEvent.click(screen.getByTestId("test-queue-trigger"));
  return screen.getByRole("dialog", { name: /Test queue/ });
}

afterEach(() => {
  cleanup();
});

describe("TestQueuePopover", () => {
  it("shows one row per group, counts groups once then shards, and expands capped members inline", () => {
    render(<TestQueuePopover nowMs={nowMs} state={busyState()} />);
    const trigger = screen.getByTestId("test-queue-trigger");
    expect(trigger).toHaveTextContent("Test queue · 4 groups (153 shards)");

    const dialog = openPopover();
    expect(within(dialog).getByText("Test queue · 4 groups (153 shards)")).toBeInTheDocument();
    expect(within(dialog).getByTestId("test-queue-header-counts")).toHaveTextContent(
      "3 groups running · 1 waiting",
    );
    const rows = within(dialog).getAllByTestId("test-queue-group");
    expect(rows).toHaveLength(4);
    expect(
      rows.map((row) => within(row).getByTestId("test-queue-group-label").textContent),
    ).toEqual([
      "fn gate 2545 · related tests",
      "fn gate 2546 · inner tests",
      "Windows rehearsal",
      "fn gate 2547 · db lanes",
    ]);
    expect(
      rows.map((row) => within(row).getByTestId("test-queue-group-counts").textContent),
    ).toEqual([
      "8 running · 52 queued shards",
      "4 running · 48 queued shards",
      "1 running · 0 queued shards",
      "0 running · 40 queued shards",
    ]);
    expect(within(rows[0]!).getByTestId("test-queue-group-oldest")).toHaveTextContent(
      /oldest start \d{2}:\d{2} · 12 min/,
    );
    expect(within(rows[1]!).getByTestId("test-queue-group-oldest")).toHaveTextContent(
      /oldest start \d{2}:\d{2} · 4 min/,
    );
    expect(within(rows[2]!).getByTestId("test-queue-group-oldest")).toHaveTextContent(
      /oldest start \d{2}:\d{2} · 1 min/,
    );
    expect(within(rows[3]!).getByTestId("test-queue-group-first-rank")).toHaveTextContent(
      "first member #101",
    );
    expect(within(rows[0]!).getByTestId("test-queue-group-resources")).toHaveTextContent(
      "Resources not reported",
    );
    expect(within(rows[3]!).queryByTestId("test-queue-group-resources")).toBeNull();

    const firstDetails = rows[0]!.querySelector("details");
    expect(firstDetails?.open).toBe(false);
    const firstSummary = rows[0]!.querySelector("summary");
    expect(firstSummary).not.toBeNull();
    fireEvent.click(firstSummary!);
    expect(firstDetails?.open).toBe(true);
    expect(within(rows[0]!).getAllByTestId("test-queue-member")).toHaveLength(20);
    expect(within(rows[0]!).getByText("+40 more")).toBeInTheDocument();
  });

  it("shows one line when no feed or the request failed", () => {
    render(
      <TestQueuePopover
        nowMs={nowMs}
        state={{
          environments: [],
          isLoading: false,
          error: new Error("network"),
          updatedAt: null,
        }}
      />,
    );
    expect(screen.getByTestId("test-queue-trigger")).toHaveTextContent("Test queue");
    const dialog = openPopover();
    expect(within(dialog).getByText("No test feed available.")).toBeInTheDocument();
    expect(within(dialog).queryByTestId("test-queue-groups")).toBeNull();
  });

  it("shows an empty live feed without inventing groups", () => {
    render(
      <TestQueuePopover
        nowMs={nowMs}
        state={{
          environments: [
            {
              id: "fn",
              label: "fn",
              state: "live",
              reported_at: "2026-12-18T10:45:00Z",
              running: 0,
              queued: 0,
              runs: [],
            },
          ],
          isLoading: false,
          error: null,
          updatedAt: nowMs,
        }}
      />,
    );
    expect(screen.getByTestId("test-queue-trigger")).toHaveTextContent(
      "Test queue · 0 groups (0 shards)",
    );
    const dialog = openPopover();
    expect(within(dialog).getByText("No tests running or queued.")).toBeInTheDocument();
    expect(within(dialog).getByTestId("test-queue-header-counts")).toHaveTextContent(
      "0 groups running · 0 waiting",
    );
  });

  it("reports a stale environment without showing its old shards", () => {
    render(
      <TestQueuePopover
        nowMs={nowMs}
        state={{
          environments: [
            {
              id: "hds",
              label: "hds",
              state: "stale",
              reported_at: "2026-12-18T10:12:00Z",
              running: 12,
              queued: 52,
              runs: [
                makeRun("old-run", "running", {
                  startedAt: "2026-12-18T09:00:00Z",
                  group: { id: "old", label: "old gate" },
                }),
              ],
            },
          ],
          isLoading: false,
          error: null,
          updatedAt: nowMs,
        }}
      />,
    );
    expect(screen.getByTestId("test-queue-trigger")).toHaveTextContent("Test queue");
    const dialog = openPopover();
    expect(within(dialog).getByText("Test queue")).toBeInTheDocument();
    expect(within(dialog).queryByTestId("test-queue-header-counts")).toBeNull();
    expect(within(dialog).getByTestId("test-queue-stale")).toHaveTextContent(
      /Reporting interrupted · last report \d{2}:\d{2}/,
    );
    expect(within(dialog).queryByTestId("test-queue-groups")).toBeNull();
    expect(within(dialog).queryByText("old gate")).toBeNull();
  });

  it("closes the popup from its header close button", () => {
    render(
      <TestQueuePopover
        nowMs={nowMs}
        state={{
          environments: [
            {
              id: "fn",
              label: "fn",
              state: "live",
              reported_at: "2026-12-18T10:45:00Z",
              running: 0,
              queued: 0,
              runs: [],
            },
          ],
          isLoading: false,
          error: null,
          updatedAt: nowMs,
        }}
      />,
    );
    const dialog = openPopover();
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("shows loading text instead of a spinner until the first response", () => {
    render(
      <TestQueuePopover
        nowMs={nowMs}
        state={{ environments: [], isLoading: true, error: null, updatedAt: null }}
      />,
    );
    expect(screen.getByTestId("test-queue-trigger")).toHaveTextContent("Test queue");
    const dialog = openPopover();
    expect(within(dialog).getByText("Loading test queue…")).toBeInTheDocument();
  });
});
