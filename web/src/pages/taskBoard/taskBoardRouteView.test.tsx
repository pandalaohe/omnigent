import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TaskBoardRoutes } from "./TaskBoardRoutes";
import type { BoardTask } from "./taskBoardData";
import { DAY } from "./taskBoardRouteData";
import { ROUTE_VIEW_KEY } from "./taskBoardRouteView";
import { BOARD_PREFERENCES_KEY } from "./taskBoardPreferences";
import { SidePanel, useBoardSidePanel } from "./SidePanel";

const now = Date.parse("2026-11-06T13:00:00Z");
const stored = () => JSON.parse(localStorage.getItem(BOARD_PREFERENCES_KEY) ?? "{}");
beforeEach(() => {
  localStorage.clear();
  vi.spyOn(Date, "now").mockReturnValue(now);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
const card = (uid: string, group: string, extra: Partial<BoardTask> = {}): BoardTask => ({
  uid,
  title: `Card ${uid}`,
  progress: "needs-action",
  created: "2026-10-01T00:00:00Z",
  updated: "2026-10-01T00:00:00Z",
  "omnigent.ai:source": group.startsWith("quiet") ? "archive" : "work",
  "omnigent.ai:group": { id: group, name: `Group ${group}` },
  ...extra,
});
function RoutedSidePanel() {
  const controller = useBoardSidePanel();
  return (
    <SidePanel controller={controller} title="Shared details">
      {null}
    </SidePanel>
  );
}

function board(tasks: BoardTask[], path = "/") {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <TaskBoardRoutes
          tasks={tasks}
          sources={[
            { id: "work", name: "Work", source: null },
            { id: "archive", name: "Archive", source: null },
          ]}
          aliases={{}}
          mode="order"
          onMode={() => {}}
          focus={[]}
          onFocus={() => {}}
          onSelect={() => {}}
          scheduled={[]}
        />
        <RoutedSidePanel />
      </MemoryRouter>
    </QueryClientProvider>
  );
}
const live = {
  progress: "in-process" as const,
  "omnigent.ai:workedBy": [{ session: "s", from: "2026-11-06" }],
};
const tasks = [
  card("1", "busy", live),
  card("2", "busy"),
  card("3", "recent", { updated: new Date(now - DAY).toISOString() }),
  card("4", "stale"),
  card("5", "quiet-a"),
];

it("gives the Routes layer first claim on Escape when the side panel is open", () => {
  render(board(tasks, "/?detail=item"));
  const routes = screen.getByRole("region", { name: "Routes" });
  fireEvent.click(routes.querySelector('.rt-stop[data-route-task="1"]')!);
  expect(screen.getByRole("region", { name: "Details: Card 1" })).toBeTruthy();
  fireEvent.keyDown(routes, { key: "Escape" });
  expect(screen.queryByRole("region", { name: "Details: Card 1" })).toBeNull();
  expect(screen.getByRole("complementary", { name: "Shared details" })).toBeTruthy();
  fireEvent.keyDown(routes, { key: "Escape" });
  expect(screen.queryByRole("complementary", { name: "Shared details" })).toBeNull();
});

it("keeps every open group in both scopes and adds only in-window closed tasks in All", () => {
  localStorage.setItem(ROUTE_VIEW_KEY, JSON.stringify({ scope: "attention" }));
  render(
    board([
      ...tasks,
      card("in-window", "closed-recent", {
        progress: "completed",
        progressUpdated: new Date(now).toISOString(),
      }),
      card("out-of-window", "closed-old", {
        progress: "completed",
        progressUpdated: new Date(now - 2 * DAY).toISOString(),
        updated: new Date(now).toISOString(),
      }),
    ]),
  );
  expect(screen.getByRole("radio", { name: "Unfinished", checked: true })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Group busy" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Group recent" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Group stale" })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Group closed-recent" })).toBeNull();
  fireEvent.click(screen.getByRole("radio", { name: "All" }));
  expect(stored().routeScope).toBe("all");
  expect(screen.getByRole("heading", { name: "Group stale" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Group closed-recent" })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Group closed-old" })).toBeNull();
});

it("persists and removes a group pin in place", () => {
  render(board(tasks));
  fireEvent.click(screen.getByRole("button", { name: "Keep in view" }));
  const panel = screen.getByRole("region", { name: "Keep in view" });
  const search = within(panel).getByPlaceholderText("Search a task or group; Enter pins the first");
  fireEvent.change(search, { target: { value: "Group stale" } });
  fireEvent.keyDown(search, { key: "Enter" });
  expect(stored().pins.groups).toEqual([JSON.stringify(["work", "stale"])]);
  expect(screen.getByRole("heading", { name: "Group stale" })).toBeTruthy();
  fireEvent.click(within(panel).getByRole("checkbox", { checked: true }));
  expect(stored().pins.groups).toEqual([]);
  expect(screen.getByRole("heading", { name: "Group stale" })).toBeTruthy();
});

it("keeps an unfinished group visible before ten more recent closed-only groups", () => {
  const open = Array.from({ length: 30 }, (_, index) =>
    card(`open-${index}`, "shelved", { progress: "in-process" }),
  );
  const closed = Array.from({ length: 10 }, (_, index) =>
    card(`closed-${index}`, `closed-${index}`, {
      progress: "completed",
      progressUpdated: new Date(now).toISOString(),
      updated: new Date(now).toISOString(),
    }),
  );
  render(board([...closed, ...open]));
  expect(screen.getByRole("heading", { name: "Group shelved" })).toBeTruthy();
  fireEvent.click(screen.getByRole("radio", { name: "All" }));
  expect(screen.getByRole("heading", { name: "Group shelved" })).toBeTruthy();
});

it("keeps a pinned queued task as a station in a crowded open group", () => {
  const queued = Array.from({ length: 30 }, (_, index) => card(`queued-${index}`, "crowded"));
  localStorage.setItem(
    ROUTE_VIEW_KEY,
    JSON.stringify({
      pins: { tasks: [JSON.stringify(["work", "queued-15"])] },
    }),
  );
  const { container } = render(board(queued));
  expect(container.querySelector('.rt-stop[data-route-task="queued-15"]')).toBeTruthy();
});

it("starts with compact rows and keeps the taller final rows once chosen", () => {
  const view = render(board(tasks));
  const lane = () =>
    view.container.querySelector<HTMLElement>(".rt-lane:not(.rt-source):not(.quiet)")!.style.height;
  expect(lane()).toBe("80px");
  fireEvent.click(screen.getByRole("button", { name: "Taller rows" }));
  expect(lane()).toBe("136px");
  expect(stored().routeRows).toBe("final");
});

it("animates flow only on live rows and caps it", () => {
  // Twenty live rows over two projects: more running segments than the cap.
  const busy = Array.from({ length: 20 }, (_, index) => {
    const source = { "omnigent.ai:source": index % 2 ? "archive" : "work" };
    return [
      card(`a${index}`, `g${index}`, { ...live, ...source }),
      card(`b${index}`, `g${index}`, { progress: "in-process", ...source }),
    ];
  }).flat();
  localStorage.setItem(ROUTE_VIEW_KEY, JSON.stringify({ scope: "all", rows: "compact" }));
  const view = render(board(busy));
  const flows = view.container.querySelectorAll(".rt-flow").length;
  expect(view.container.querySelectorAll(".rt-stop .rt-running")).toHaveLength(20);
  expect(flows).toBe(12);
  expect(view.container.querySelectorAll(".rt-symbol.rt-held").length).toBeGreaterThan(0);
});

it("dims the map for a connector only once the pointer rests on it", () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const linked = [
    card("x", "busy", { ...live, relatedTo: { y: { relation: { parent: true } } } }),
    card("y", "recent", { updated: new Date(now - DAY).toISOString() }),
  ];
  const view = render(board(linked));
  const edge = view.container.querySelector(".rt-edge-hit")!;
  fireEvent.mouseEnter(edge);
  fireEvent.mouseLeave(edge);
  act(() => vi.advanceTimersByTime(200));
  expect(view.container.querySelector(".rt-edge-hover")).toBeNull();
  fireEvent.mouseEnter(edge);
  act(() => vi.advanceTimersByTime(200));
  expect(view.container.querySelector(".rt-edge-hover")).toBeTruthy();
  vi.useRealTimers();
});

it("keeps explicit pins in All without restoring old tasks refreshed by a source", () => {
  const old = new Date(now - 10 * DAY).toISOString();
  const cards = [
    card("1", "busy", live),
    card("late", "closed-late", {
      progress: "completed",
      progressUpdated: new Date(now - 2 * DAY).toISOString(),
      updated: new Date(now - DAY).toISOString(),
    }),
    card("archived", "archive-task", { progress: "completed", progressUpdated: old, updated: old }),
    card("gone", "archive-group", { progress: "completed", progressUpdated: old, updated: old }),
  ];
  localStorage.setItem(
    ROUTE_VIEW_KEY,
    JSON.stringify({
      scope: "all",
      pins: {
        tasks: [JSON.stringify(["work", "archived"])],
        groups: [JSON.stringify(["work", "archive-group"])],
      },
    }),
  );
  const view = render(board(cards));
  expect(screen.queryByRole("heading", { name: "Group closed-late" })).toBeNull();
  for (const name of ["Group archive-task", "Group archive-group"])
    expect(screen.getByRole("heading", { name })).toBeTruthy();
  for (const uid of ["archived", "gone"])
    expect(view.container.querySelector(`.rt-stop[data-route-task="${uid}"]`)).toBeTruthy();
});

it("keeps a focused connector's highlight and tooltip on the current data", () => {
  const recent = new Date(now - DAY).toISOString();
  const linked = (title: string, extra: BoardTask[] = [], related = true) => [
    card("x", "busy", {
      ...live,
      ...(related && { relatedTo: { y: { relation: { parent: true } } } }),
    }),
    card("y", "recent", { title, updated: recent }),
    ...extra,
  ];
  const view = render(board(linked("Card y")));
  fireEvent.focus(view.container.querySelector(".rt-edge-hit")!);
  expect(screen.getByRole("tooltip").textContent).toContain("Card y");
  // Same identities; a finished card ahead of x moves its station, so the connector path changes.
  const earlier = card("w", "busy", {
    progress: "completed",
    progressUpdated: new Date(now - 3_600_000).toISOString(),
  });
  view.rerender(board(linked("Renamed y", [earlier])));
  expect(screen.getByRole("tooltip").textContent).toContain("Renamed y");
  const current = view.container.querySelector(".rt-svg:not(.rt-highlights) .rt-connection")!;
  expect(view.container.querySelector(".rt-highlights .rt-connection")?.getAttribute("d")).toBe(
    current.getAttribute("d"),
  );
  view.rerender(board(linked("Renamed y", [earlier], false)));
  expect(screen.queryByRole("tooltip")).toBeNull();
  expect(view.container.querySelector(".rt-highlights")).toBeNull();
  expect(view.container.querySelector(".rt-edge-hover")).toBeNull();
});

it("drops a hub highlight on a mode switch and once its station leaves the map", () => {
  const hubbed = (extra: Partial<BoardTask> = {}) => [
    card("h", "busy", {
      ...live,
      "omnigent.ai:sourceDisplay": {
        version: 1,
        hub: { scope: "explicit", members: [{ source: "work", uid: "m" }] },
      } as BoardTask["omnigent.ai:sourceDisplay"],
      ...extra,
    }),
    card("m", "recent", { updated: new Date(now - DAY).toISOString() }),
  ];
  const view = render(board(hubbed()));
  const highlight = () => view.container.querySelector(".rt-highlights");
  fireEvent.focus(view.container.querySelector(".rt-hub-badge")!);
  expect(highlight()).toBeTruthy();
  fireEvent.click(screen.getByRole("radio", { name: "By time" }));
  expect(highlight()).toBeNull();
  fireEvent.focus(view.container.querySelector(".rt-hub-badge")!);
  expect(highlight()).toBeTruthy();
  // Still a hub in the data, but closed long ago: its station leaves the map.
  const old = new Date(now - 10 * DAY).toISOString();
  view.rerender(
    board(
      hubbed({
        progress: "completed",
        progressUpdated: old,
        updated: old,
        "omnigent.ai:workedBy": [],
      }),
    ),
  );
  expect(view.container.querySelector('.rt-stop[data-route-task="h"]')).toBeNull();
  expect(highlight()).toBeNull();
});

it("does not let a delayed connector hover land after a refresh replaced its relation", () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const linked = (relation: Record<string, boolean>) => [
    card("x", "busy", { ...live, relatedTo: { y: { relation } } }),
    card("y", "recent", { updated: new Date(now - DAY).toISOString() }),
  ];
  const view = render(board(linked({ parent: true })));
  const edge = view.container.querySelector(".rt-edge-hit")!;
  fireEvent.mouseEnter(edge);
  view.rerender(board(linked({ "omnigent.ai:depends-on": true })));
  expect(view.container.querySelector(".rt-edge-hit")).toBe(edge);
  act(() => vi.advanceTimersByTime(200));
  expect(screen.queryByRole("tooltip")).toBeNull();
  // The old relation coming back must not revive a hover nobody rests on.
  view.rerender(board(linked({ parent: true })));
  expect(screen.queryByRole("tooltip")).toBeNull();
  expect(view.container.querySelector(".rt-edge-hover")).toBeNull();
  vi.useRealTimers();
});
