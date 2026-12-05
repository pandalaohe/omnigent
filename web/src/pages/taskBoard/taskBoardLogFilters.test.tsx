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

it("filters rows by project source, and by a task state the log can name", () => {
  const { tasks, events } = fixture([
    { uid: "alpha", hoursAgo: 0.5 },
    { uid: "beta", hoursAgo: 1, progress: "completed" },
  ]);
  // A second source arrives with its own task, so the project chips differ.
  tasks.push({
    uid: "gamma",
    title: "gamma",
    progress: "in-process",
    "omnigent.ai:source": "handbook",
    "omnigent.ai:sourceDisplay": {
      version: 1,
      identity: { key: "gamma", label: "gamma", groupId: "group-3", groupLabel: "Group three" },
      events: [
        {
          id: "gamma-row",
          at: iso(2),
          kind: "open",
          task: { source: "handbook", uid: "gamma" },
          agentId: "codex",
          host: "bench-host",
        },
      ],
    },
  });
  events.push({
    source: "handbook",
    uid: "gamma",
    id: "gamma-row",
    time: iso(2),
    kind: "open",
  });
  const view = renderLog({ tasks, events });
  expect(view.rows()).toEqual(["alpha", "beta", "gamma"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Project" }), {
    target: { value: "handbook" },
  });
  expect(view.rows()).toEqual(["gamma"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Project" }), { target: { value: "" } });
  fireEvent.change(screen.getByRole("combobox", { name: "State" }), { target: { value: "done" } });
  expect(view.rows()).toEqual(["beta"]);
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
    target: { value: "group-2" },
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
    savedFilters: [{ id: "two", name: "Only group two", filters: { group: "group-2" } }],
  });
  expect(view.rows()).toEqual(["alpha", "beta"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Saved filters" }), {
    target: { value: "two" },
  });
  expect(view.rows()).toEqual(["beta"]);
  expect(JSON.parse(screen.getByTestId("filters").textContent!)).toEqual({ group: "group-2" });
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
