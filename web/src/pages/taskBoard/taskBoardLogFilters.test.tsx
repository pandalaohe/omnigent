import { useState } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type { BoardFilters } from "./BoardFilterBar";
import { TaskBoardLog } from "./TaskBoardLog";
import type { BoardEvent } from "./taskBoardActivityData";
import type { BoardTask } from "./taskBoardData";
import type { TaskDisplay } from "./taskBoardDisplay";

afterEach(cleanup);

/** Anchored to the running clock so day grouping and time windows stay stable. */
const current = Date.now();
const iso = (hoursAgo: number) => new Date(current - hoursAgo * 3600000).toISOString();

interface Spec {
  uid: string;
  id?: string;
  hoursAgo: number;
  agent?: string;
  host?: string;
  group?: [string, string];
  progress?: BoardTask["progress"];
  kind?: string;
}

/**
 * One row per spec: the same id in the canonical history and in the rich display
 * events so the log merges them instead of listing the event twice.
 */
function fixture(specs: Spec[]) {
  const tasks = specs.map((spec) => {
    const group = spec.group ?? ["group-1", "Group one"];
    const display: TaskDisplay = {
      version: 1,
      identity: { key: spec.uid, label: spec.uid, groupId: group[0], groupLabel: group[1] },
      events: [
        {
          id: spec.id ?? `${spec.uid}-row`,
          at: iso(spec.hoursAgo),
          // The rich projection wins over the canonical kind, so both agree here.
          kind: (spec.kind ?? "open") as "open",
          task: { source: "engineering", uid: spec.uid },
          agentId: spec.agent ?? "codex",
          host: spec.host ?? "bench-host",
        },
      ],
    };
    return {
      uid: spec.uid,
      title: spec.uid,
      "omnigent.ai:source": "engineering",
      progress: spec.progress,
      "omnigent.ai:sourceDisplay": display,
    } satisfies BoardTask;
  });
  const events = specs.map((spec): BoardEvent => ({
    source: "engineering",
    uid: spec.uid,
    id: spec.id ?? `${spec.uid}-row`,
    time: iso(spec.hoursAgo),
    kind: spec.kind ?? "open",
  }));
  return { tasks, events };
}

/** Mirrors the page: the shared filters live outside the log and read back into it. */
const NO_FILTERS: BoardFilters = {};

function Fixture({
  tasks,
  events,
  initial = NO_FILTERS,
  savedFilters,
}: {
  tasks: BoardTask[];
  events: BoardEvent[];
  initial?: BoardFilters;
  savedFilters?: { id: string; name: string; filters: BoardFilters }[];
}) {
  const [filters, setFilters] = useState<BoardFilters>(initial);
  return (
    <>
      <TaskBoardLog
        tasks={tasks}
        sessions={[]}
        events={events}
        filters={filters}
        onFilterChange={setFilters}
        savedFilters={savedFilters}
        onSelect={vi.fn()}
      />
      <output data-testid="filters">{JSON.stringify(filters)}</output>
    </>
  );
}

function renderLog(props: Parameters<typeof Fixture>[0]) {
  const view = render(
    <MemoryRouter>
      <Fixture {...props} />
    </MemoryRouter>,
  );
  const rows = () => [...view.container.querySelectorAll(".lr b")].map((node) => node.textContent);
  return { ...view, rows };
}

it("offers the shared filter bar with sort in the log", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5 },
    { uid: "beta", hoursAgo: 1 },
  ]);
  renderLog({ tasks, events });
  expect(screen.getByRole("group", { name: "Board filters" })).toBeTruthy();
  expect(screen.getByRole("combobox", { name: "Sort" })).toBeTruthy();
  expect(screen.getByRole("combobox", { name: "Group" })).toBeTruthy();
  expect(screen.getByRole("combobox", { name: "Host" })).toBeTruthy();
  expect(screen.getByRole("combobox", { name: "Agent" })).toBeTruthy();
  expect(screen.getByRole("combobox", { name: "Time window" })).toBeTruthy();
});

it("keeps the newest row first by default and reverses the order when sort asks for the oldest", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5 },
    { uid: "beta", hoursAgo: 1 },
    { uid: "gamma", hoursAgo: 2 },
  ]);
  const view = renderLog({ tasks, events });
  expect(view.rows()).toEqual(["alpha", "beta", "gamma"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Sort" }), {
    target: { value: "oldest" },
  });
  expect(view.rows()).toEqual(["gamma", "beta", "alpha"]);
  expect(JSON.parse(screen.getByTestId("filters").textContent!)).toEqual({ sort: "oldest" });
});

it("filters rows by a task state the log can name", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5 },
    { uid: "beta", hoursAgo: 1, progress: "completed" },
  ]);
  const view = renderLog({ tasks, events });
  expect(view.rows()).toEqual(["alpha", "beta"]);
  fireEvent.change(screen.getByRole("combobox", { name: "State" }), { target: { value: "done" } });
  expect(view.rows()).toEqual(["beta"]);
  expect(JSON.parse(screen.getByTestId("filters").textContent!)).toEqual({ state: "done" });
});

it("offers no project chip, because log rows carry a source and a group", () => {
  const { tasks, events } = fixture([{ uid: "alpha", hoursAgo: 0.5 }]);
  renderLog({ tasks, events });
  expect(screen.queryByRole("combobox", { name: "Project" })).toBeNull();
  expect(screen.getByRole("combobox", { name: "Group" })).toBeTruthy();
});

it("filters rows by the shared group, host, agent, state and window filters", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5 },
    { uid: "beta", hoursAgo: 40, progress: "in-process" },
    {
      uid: "gamma",
      hoursAgo: 1,
      agent: "claude",
      host: "other-host",
      group: ["group-2", "Group two"],
    },
  ]);
  const view = renderLog({ tasks, events });
  expect(view.rows()).toEqual(["alpha", "gamma", "beta"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Group" }), {
    target: { value: JSON.stringify(["engineering", "group-2"]) },
  });
  expect(view.rows()).toEqual(["gamma"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Group" }), { target: { value: "" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Host" }), {
    target: { value: "other-host" },
  });
  expect(view.rows()).toEqual(["gamma"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Host" }), { target: { value: "" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Agent" }), {
    target: { value: "claude" },
  });
  expect(view.rows()).toEqual(["gamma"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Agent" }), { target: { value: "" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Time window" }), {
    target: { value: "24h" },
  });
  expect(view.rows()).toEqual(["alpha", "gamma"]);
  expect(JSON.parse(screen.getByTestId("filters").textContent!)).toEqual({ window: "24h" });
});

it("keeps the kind filter and group-by controls working beside the shared bar", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5, kind: "start" },
    { uid: "beta", hoursAgo: 1, kind: "open" },
  ]);
  const view = renderLog({ tasks, events });
  expect(view.rows()).toEqual(["alpha", "beta"]);
  fireEvent.click(screen.getByRole("radio", { name: "Created" }));
  expect(view.rows()).toEqual(["beta"]);
  fireEvent.click(screen.getByRole("radio", { name: "All" }));
  expect(view.rows()).toEqual(["alpha", "beta"]);
  fireEvent.click(screen.getByRole("radio", { name: "By task group" }));
  expect(screen.getByRole("heading", { name: /Group one/ })).toBeTruthy();
});

it("shows saved filters beside the shared filters and applies one", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5, group: ["group-1", "Group one"] },
    { uid: "beta", hoursAgo: 1, group: ["group-2", "Group two"] },
  ]);
  const view = renderLog({
    tasks,
    events,
    savedFilters: [
      {
        id: "two",
        name: "Only group two",
        filters: { group: JSON.stringify(["engineering", "group-2"]) },
      },
    ],
  });
  expect(view.rows()).toEqual(["alpha", "beta"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Saved filters" }), {
    target: { value: "two" },
  });
  expect(view.rows()).toEqual(["beta"]);
  expect(JSON.parse(screen.getByTestId("filters").textContent!)).toEqual({
    group: JSON.stringify(["engineering", "group-2"]),
  });
});

it("explains an empty log when the shared filters match nothing", () => {
  const { tasks, events } = fixture([{ uid: "alpha", hoursAgo: 0.5 }]);
  renderLog({ tasks, events, initial: { agent: "claude" } });
  expect(screen.getByText("No results match these filters")).toBeTruthy();
});

it("targets the control segments by the radiogroups it actually renders", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5 },
    { uid: "beta", hoursAgo: 1 },
  ]);
  const view = renderLog({ tasks, events });
  const bar = view.container.querySelector(".l-bar")!;
  // The narrow-screen rule scrolls `.l-bar > [role=radiogroup]`. Segmented
  // renders the radiogroup as the direct child itself, with no wrapper, so the
  // rule must target that element rather than an inner one.
  const segments = [...bar.children].filter((child) => child.getAttribute("role") === "radiogroup");
  expect(segments).toHaveLength(2);
  for (const segment of segments)
    expect([...segment.children].every((child) => child.tagName === "BUTTON")).toBe(true);
});

it("focuses the log's first filter control on the slash shortcut", () => {
  const { tasks, events } = fixture([{ uid: "alpha", hoursAgo: 0.5 }]);
  renderLog({ tasks, events });
  fireEvent.keyDown(document.body, { key: "/" });
  expect(document.activeElement).toBe(screen.getByRole("combobox", { name: "Group" }));
});

it("writes filters into the shared state without a filter-aware parent", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5 },
    { uid: "beta", hoursAgo: 1 },
  ]);
  render(
    <MemoryRouter>
      <TaskBoardLog tasks={tasks} sessions={[]} events={events} onSelect={vi.fn()} />
    </MemoryRouter>,
  );
  expect(screen.queryByRole("group", { name: "Board filters" })).toBeNull();
  expect(document.querySelectorAll(".lr")).toHaveLength(2);
});

/** A check event whose host lives on the receipt, not on the event. */
function checkFixture() {
  const task: BoardTask = {
    uid: "checked",
    title: "checked",
    progress: "in-process",
    "omnigent.ai:source": "engineering",
    "omnigent.ai:sourceDisplay": {
      version: 1,
      identity: { key: "checked", label: "checked", groupId: "g1", groupLabel: "G one" },
      checks: [{ id: "check-1", host: "receipt-host", verdict: "passed", count: 4, at: iso(1) }],
      events: [
        {
          id: "check-row",
          at: iso(1),
          kind: "check",
          task: { source: "engineering", uid: "checked" },
          checkId: "check-1",
          agentId: "codex",
        },
      ],
    },
  };
  return { tasks: [task], events: [] as BoardEvent[] };
}

it("filters by the host a check row displays, which comes from its receipt", () => {
  const { tasks, events } = checkFixture();
  const view = renderLog({ tasks, events });
  expect(view.rows()).toEqual(["checked"]);
  const host = screen.getByRole<HTMLSelectElement>("combobox", { name: "Host" });
  // The row prints the receipt host, so the option and the match use it too.
  expect([...host.options].map((option) => option.value)).toContain("receipt-host");
  fireEvent.change(host, { target: { value: "receipt-host" } });
  expect(view.rows()).toEqual(["checked"]);
  fireEvent.change(host, { target: { value: "" } });
  expect(view.rows()).toEqual(["checked"]);
});

it("counts only the daily change events that match the filters", () => {
  const task: BoardTask = {
    uid: "changing",
    title: "changing",
    progress: "in-process",
    "omnigent.ai:source": "engineering",
  };
  // The changes differ by actor, and one is old enough for the window filter.
  const change = (id: string, hoursAgo: number, actor: string): BoardEvent => ({
    source: "engineering",
    uid: "changing",
    id,
    time: iso(hoursAgo),
    kind: "field",
    field: "progress",
    actor,
  });
  const events = [
    change("by-codex", 1, "codex"),
    change("by-claude", 2, "claude"),
    change("beyond-window", 25, "claude"),
  ];
  const view = renderLog({ tasks: [task], events });
  fireEvent.click(screen.getByRole("radio", { name: "By task group" }));
  // Summaries hold one day each, so the matched changes are summed across them.
  const counted = () =>
    [...view.container.querySelectorAll(".lr .lt")].reduce(
      (total, node) => total + Number(node.textContent?.match(/(\d+) field changes/)?.[1] ?? 0),
      0,
    );
  // Every in-window change is counted, whichever actor made it.
  expect(counted()).toBe(3);
  fireEvent.change(screen.getByRole("combobox", { name: "Agent" }), {
    target: { value: "claude" },
  });
  // The excluded codex change leaves the summary's count and its detail list.
  expect(counted()).toBe(2);
  fireEvent.change(screen.getByRole("combobox", { name: "Agent" }), { target: { value: "" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Time window" }), {
    target: { value: "24h" },
  });
  // The change older than the window no longer counts.
  expect(counted()).toBe(2);
});

it("keeps same-id groups from different sources apart in the group filter", () => {
  const make = (source: string, uid: string): BoardTask => ({
    uid,
    title: uid,
    progress: "in-process",
    "omnigent.ai:source": source,
    "omnigent.ai:sourceDisplay": {
      version: 1,
      identity: { key: uid, label: uid, groupId: "shared", groupLabel: "Shared label" },
      events: [
        {
          id: `${uid}-row`,
          at: iso(1),
          kind: "open",
          task: { source, uid },
          agentId: "codex",
          host: "bench-host",
        },
      ],
    },
  });
  const tasks = [make("engineering", "one"), make("handbook", "two")];
  const events: BoardEvent[] = ["engineering", "handbook"].map((source, index) => ({
    source,
    uid: index ? "two" : "one",
    id: index ? "two-row" : "one-row",
    time: iso(1),
    kind: "open",
  }));
  const view = renderLog({ tasks, events });
  expect(view.rows()).toEqual(["one", "two"]);
  const group = screen.getByRole<HTMLSelectElement>("combobox", { name: "Group" });
  const labels = [...group.options].map((option) => option.textContent);
  // Two distinct groups with one label: each option names its own source.
  const shared = labels.filter((label) => label?.includes("Shared label"));
  expect(shared).toHaveLength(2);
  expect(new Set(shared).size).toBe(2);
  const first = [...group.options].find((option) => option.value);
  fireEvent.change(group, { target: { value: first!.value } });
  expect(view.rows()).toHaveLength(1);
});

it("orders groups by their first displayed row in the chosen direction", () => {
  const make = (uid: string, group: string, hoursAgo: number): BoardTask => ({
    uid,
    title: uid,
    progress: "in-process",
    "omnigent.ai:source": "engineering",
    "omnigent.ai:sourceDisplay": {
      version: 1,
      identity: { key: uid, label: uid, groupId: group, groupLabel: group },
      events: [
        {
          id: `${uid}-row`,
          at: iso(hoursAgo),
          kind: "open",
          task: { source: "engineering", uid },
          agentId: "codex",
          host: "bench-host",
        },
      ],
    },
  });
  const tasks = [
    make("a-new", "aaa", 1),
    make("a-mid", "aaa", 2.5),
    make("b-new", "bbb", 3),
    make("b-old", "bbb", 4),
  ];
  const events: BoardEvent[] = tasks.map((task) => ({
    source: "engineering",
    uid: task.uid,
    id: `${task.uid}-row`,
    time: iso(task.uid === "a-new" ? 1 : task.uid === "a-mid" ? 2.5 : task.uid === "b-new" ? 3 : 4),
    kind: "open",
  }));
  const view = renderLog({ tasks, events });
  fireEvent.click(screen.getByRole("radio", { name: "By task group" }));
  const headings = () =>
    [...view.container.querySelectorAll(".l-g h4")].map((node) => node.textContent);
  // Newest first: aaa holds the newest row, so it leads.
  expect(headings()[0]).toContain("aaa");
  expect(view.rows()).toEqual(["a-new", "a-mid", "b-new", "b-old"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Sort" }), {
    target: { value: "oldest" },
  });
  // Oldest first: bbb holds the oldest row, so the groups swap.
  expect(headings()[0]).toContain("bbb");
  expect(view.rows()).toEqual(["b-old", "b-new", "a-mid", "a-new"]);
});

it("freezes the time-window cutoff with the paused rows", () => {
  const now = Date.now();
  const at = (hoursAgo: number) => new Date(now - hoursAgo * 3600000).toISOString();
  const event: BoardEvent = {
    source: "engineering",
    uid: "one",
    id: "old",
    time: at(23.5),
    kind: "open",
  };
  const task: BoardTask = {
    uid: "one",
    title: "one",
    progress: "in-process",
    "omnigent.ai:source": "engineering",
  };
  // The row sits inside the 24-hour window, then the clock crosses it.
  let clock = now;
  const realNow = Date.now;
  Date.now = () => clock;
  try {
    const view = render(
      <MemoryRouter>
        <TaskBoardLog
          tasks={[task]}
          sessions={[]}
          events={[event]}
          filters={{ window: "24h" }}
          onFilterChange={vi.fn()}
          onSelect={vi.fn()}
        />
      </MemoryRouter>,
    );
    const rows = () =>
      [...view.container.querySelectorAll(".lr b")].map((node) => node.textContent);
    expect(rows()).toEqual(["one"]);
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    expect(screen.getByRole("button", { name: /Resume/ })).toBeTruthy();
    // An hour later the row is outside the window. Expanding it re-renders the
    // paused log, which must keep the row and the cutoff it was frozen with.
    clock = now + 3600000;
    fireEvent.click(view.container.querySelector(".lr")!);
    expect(rows()).toEqual(["one"]);
    // Resuming reads the live cutoff, which now excludes the row.
    fireEvent.click(screen.getByRole("button", { name: /Resume/ }));
    expect(rows()).toEqual([]);
    expect(screen.getByText("No results match these filters")).toBeTruthy();
  } finally {
    Date.now = realNow;
  }
});
