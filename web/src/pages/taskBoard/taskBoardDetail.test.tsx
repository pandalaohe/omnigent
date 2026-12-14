import userEvent from "@testing-library/user-event";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TaskBoardDetail } from "./TaskBoardDetail";
import type { BoardTask } from "./taskBoardData";
import type { DisplaySession } from "./taskBoardDisplay";
import { boardGroupColors, boardSessionRows } from "./taskBoardSessionData";
import type { BoardSession } from "./taskBoardNative";
import type * as TaskBoardNative from "./taskBoardNative";
import type { SourceCache } from "./taskBoardSnapshotData";
import { isLookupSummary, markLookupSummary } from "./taskBoardCardData";
import { useTaskLookup } from "./TaskBoardCardBlocks";

const detailRows = vi.hoisted(() => ({ rows: [] as BoardSession[] }));
vi.mock("./taskBoardNative", async (importOriginal) => ({
  ...(await importOriginal<typeof TaskBoardNative>()),
  useBoardSessionDetails: (ids: string[]) =>
    detailRows.rows.filter((data) => ids.includes(data.id)).map((data) => ({ data })),
}));
afterEach(() => {
  cleanup();
  detailRows.rows = [];
});
it("uses readable task names and agent names in selected-session headings and timeline tooltips", () => {
  const internal = "abcdef0123456789abcdef0123456789";
  const current: BoardTask = {
    ...task,
    title: "Readable task",
    "omnigent.ai:sourceDisplay": {
      version: 1,
      identity: { key: "ENG-1", label: `ENG-1@${internal}`, groupId: internal },
      intervals: [
        {
          id: "span",
          from: "2026-11-12T01:00:00Z",
          to: "2026-11-12T02:00:00Z",
          agentId: internal,
          origin: "event",
        },
      ],
    },
  };
  const { container } = mount(current, "source-session");
  expect(container.querySelector(".tb-dc-title")?.textContent).toBe("Readable task");
  const title = container.querySelector(".tb-dc-segment")?.getAttribute("title");
  expect(title).toContain("Agent");
  expect(title).not.toContain(internal);
});
const asOf = "2026-11-12T04:00:00Z";
const ref = { source: "example", uid: "task" };
const sessions: DisplaySession[] = Array.from({ length: 5 }, (_, index) => ({
  id: `session-${index}`,
  task: ref,
  role: "root",
  agentId: index ? "unknown" : "codex",
  label: `Agent ${index}`,
  title: `Session ${index}`,
  status: index ? "archived" : "running",
  createdAt: "2026-11-12T02:00:00Z",
  lastActivityAt: "2026-11-12T03:00:00Z",
  archivedAt: index ? asOf : undefined,
  cost: { amount: index ? null : 0.06, kind: "estimate" },
  now: "Current work",
  next: "Next work",
  need: "Decision required",
}));
const task: BoardTask = {
  uid: "task",
  title: "Example task",
  "omnigent.ai:source": "example",
  "omnigent.ai:sourceDisplay": {
    version: 1,
    state: "running",
    identity: {
      key: "ENG-1",
      label: "Example task",
      groupId: "work",
      groupLabel: "Example group",
      groupBadge: "ENG",
    },
    current: "Current fallback",
    next: "Next fallback",
    sessions,
    intervals: [
      {
        id: "span",
        from: "2026-11-12T01:00:00Z",
        to: null,
        agentId: "pi",
        origin: "event",
        cost: { amount: 999, kind: "actual" },
      },
    ],
    quotes: [
      {
        id: "quote",
        text: "Literal <script>example</script> text",
        date: "2026-11-12",
        task: ref,
        showInSummary: false,
      },
    ],
    commits: Array.from({ length: 5 }, (_, index) => ({
      id: String(index),
      sha: `abcdef${index}`,
      subject: `Subject ${index}`,
      at: `2026-11-12T0${index}:00:00Z`,
    })),
    checks: [{ id: "check", host: "workstation", verdict: "failed", count: 0, at: asOf }],
    relations: Array.from({ length: 5 }, (_, index) => ({
      id: String(index),
      from: { source: "example", uid: `other-${index}` },
      to: ref,
      kind: "dependency",
      origin: "manual",
      provenance: "Source note",
    })),
  },
};
const other: BoardTask = {
  uid: "other-0",
  title: "Upstream task",
  "omnigent.ai:source": "example",
};
function markedSummary(): BoardTask {
  const summary: BoardTask = {
    uid: "looked",
    title: "Looked up",
    "omnigent.ai:source": "example",
    progress: "in-process",
    "omnigent.ai:sourceDisplay": {
      version: 1,
      sessions: [{ id: "s", status: "running" } as unknown as DisplaySession],
    },
  };
  markLookupSummary(summary);
  return summary;
}
function mount(
  current = task,
  selectedSessionId?: string,
  native: boolean | BoardSession[] = false,
  allTasks = [current, other],
  inSidePanel = false,
  withCache = true,
  seed?: (client: QueryClient) => void,
) {
  const cache = {
    display: { version: 1, asOf, timeZone: "UTC", checkHosts: ["workstation", "other-host"] },
  } as SourceCache;
  const onSelect = vi.fn(),
    onClose = vi.fn();
  const client = new QueryClient();
  seed?.(client);
  client.setQueryData(["taskBoard", "system"], {
    hosts: [
      { host_id: "station", name: "station.example.test" },
      { host_id: "other", name: "other.example.test" },
    ],
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TaskBoardDetail
          task={current}
          inSidePanel={inSidePanel}
          tasks={allTasks}
          sessions={
            Array.isArray(native)
              ? native
              : native
                ? [{ id: "session-1", title: "Session 1", status: "idle", archived: true }]
                : []
          }
          sourceCache={withCache ? cache : undefined}
          onSelect={onSelect}
          onClose={onClose}
          selectedSessionId={selectedSessionId}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, onSelect, onClose };
}
it("renders distinct current, need and next, estimated sessions-first cost, checks, literal quote and recent three commits", () => {
  const { container } = mount();
  expect(screen.getByText("Current work")).toBeTruthy();
  expect(container.querySelector(".tb-dc-group-badge")?.textContent).toBe("ENG");
  expect(screen.getByText("Decision required")).toBeTruthy();
  expect(screen.getByText("Next work")).toBeTruthy();
  expect(
    within(container.querySelector(".tb-dc-tiles") as HTMLElement).getByText("$0.06"),
  ).toBeTruthy();
  expect(screen.queryByText("$999.00")).toBeNull();
  expect(container.querySelector(".tb-dc-tile.failed")?.textContent).toContain("0 items");
  expect(container.querySelector(".tb-dc-tile.failed")?.textContent).toContain(
    "other-host No record",
  );
  expect(container.querySelector(".tb-dc-segment")?.getAttribute("title")).toContain("Pi");
  expect(container.querySelectorAll(".tb-dc-commits li")).toHaveLength(3);
  expect(container.querySelector(".tb-dc-commits li")?.textContent).toContain("abcdef4");
  expect(container.querySelector("blockquote")?.textContent).toContain("<script>example</script>");
  expect(container.querySelector("script")).toBeNull();
});
it("opens a lookup summary whose source sessions are slim without crashing", () => {
  const summary = markedSummary();
  const { container } = mount(summary, undefined, false, [summary]);
  expect(container.querySelector(".tb-dc-title")?.textContent).toBe("Looked up");
});
it("waits for the item read before looking up shown relations", () => {
  const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
  const parent: BoardTask = {
    uid: "parent",
    title: "Parent",
    "omnigent.ai:source": "example",
    relatedTo: { far: { relation: { child: true } } },
  };
  mount(parent, undefined, false, [parent], false, false);
  const urls = fetchSpy.mock.calls.map(([input]) => String(input));
  expect(urls.some((url) => url.includes("/v1/me/tasks/item"))).toBe(true);
  expect(urls.some((url) => url.includes("/v1/me/tasks/lookup"))).toBe(false);
  fetchSpy.mockRestore();
});
it("keeps a refreshed lookup result openable", async () => {
  const titles = ["First", "Second"];
  vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
    Response.json({
      entries: [{ uid: "far", title: titles.shift(), "omnigent.ai:source": "example" }],
    }),
  );
  const client = new QueryClient();
  const refs = [{ source: "example", uid: "far" }];
  const { result } = renderHook(() => useTaskLookup(refs), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await waitFor(() => expect(result.current.data?.[0]?.title).toBe("First"));
  await act(() => client.invalidateQueries({ queryKey: ["taskBoard", "lookup"] }));
  await waitFor(() => expect(result.current.data?.[0]?.title).toBe("Second"));
  expect(isLookupSummary(result.current.data?.[0])).toBe(true);
  vi.restoreAllMocks();
});
it("waits for a stale item's refetch before looking up shown relations", () => {
  const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
  const parent: BoardTask = {
    uid: "parent",
    title: "Parent",
    "omnigent.ai:source": "example",
    relatedTo: { far: { relation: { child: true } } },
  };
  mount(parent, undefined, false, [parent], false, false, (client) =>
    client.setQueryData(
      ["taskBoard", "item", "example", "parent", undefined, undefined, undefined],
      parent,
      { updatedAt: 1 },
    ),
  );
  const urls = fetchSpy.mock.calls.map(([input]) => String(input));
  expect(urls.some((url) => url.includes("/v1/me/tasks/item"))).toBe(true);
  expect(urls.some((url) => url.includes("/v1/me/tasks/lookup"))).toBe(false);
  fetchSpy.mockRestore();
});
it("lists every linked session, the selected one included, and invents no source-only exits", () => {
  const { container } = mount(task, "session-0");
  expect(container.querySelector(".tb-dc-now")).toBeNull();
  const block = container.querySelector(".tb-card-sessions") as HTMLElement;
  expect(within(block).getByText("Session 0")).toBeTruthy();
  expect(block.querySelectorAll("li")).toHaveLength(5);
  expect(block.querySelector("a")).toBeNull();
});
it("selects scoped relations, lists up to ten per side and closes without executing actions", () => {
  const { container, onSelect, onClose } = mount();
  expect(container.querySelectorAll(".tb-card-rel")).toHaveLength(5);
  expect(container.querySelector(".tb-card-more")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Upstream task/ }));
  expect(onSelect).toHaveBeenCalledWith(other);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(onClose).toHaveBeenCalledOnce();
});
it("keeps missing cost absent and known zero visible without empty footer scaffolding", () => {
  const { container, unmount } = mount({ ...task, "omnigent.ai:sourceDisplay": { version: 1 } });
  expect(container.querySelector(".tb-dc-footer")).toBeNull();
  expect(screen.queryByText("Cost")).toBeNull();
  expect(screen.queryByText("Handlers")).toBeNull();
  expect(screen.queryByText("Tests")).toBeNull();
  expect(screen.queryByText("Commits")).toBeNull();
  unmount();
  mount({
    ...task,
    "omnigent.ai:sourceDisplay": {
      version: 1,
      intervals: [
        {
          id: "zero",
          from: asOf,
          to: asOf,
          agentId: "unknown",
          origin: "event",
          cost: { amount: 0, kind: "actual" },
        },
      ],
    },
  });
  expect(screen.getByText("$0.00")).toBeTruthy();
  expect(document.querySelector(".tb-dc-segment.live")).toBeNull();
});

it("opens a real session outside the board frame in a new tab", () => {
  window.history.replaceState({}, "", "/frame/task-board");
  const { container } = mount(task, "session-0", true);
  const link = container.querySelector(".tb-card-sessions a");
  expect(link?.getAttribute("href")).toBe("/c/session-1");
  expect(link?.getAttribute("target")).toBe("_blank");
  expect(link?.getAttribute("rel")).toContain("noopener");
  window.history.replaceState({}, "", "/");
});

it("does not charge a session whose explicit task reference belongs to another source", () => {
  const foreign = {
    ...sessions[0],
    task: { source: "other", uid: "task" },
    cost: { amount: 500, kind: "actual" as const },
  };
  mount({ ...task, "omnigent.ai:sourceDisplay": { version: 1, sessions: [foreign] } });
  expect(screen.queryByText("$500.00")).toBeNull();
  expect(screen.queryByText("Cost")).toBeNull();
});

it.each(["next", "first"])(
  "retains %s ordering and a dependency on both ends in frame mode",
  (relation) => {
    window.history.replaceState({}, "", "/frame/task-board");
    const left: BoardTask = {
      uid: "left",
      title: "Left",
      "omnigent.ai:source": "example",
      relatedTo: { right: { relation: { [relation]: true, "omnigent.ai:depends-on": true } } },
    };
    const right: BoardTask = { uid: "right", title: "Right", "omnigent.ai:source": "example" };
    const kinds = (root: HTMLElement) =>
      [...root.querySelectorAll(".tb-card-rel-kind")].map((node) => node.textContent);
    const view = mount(left, undefined, false, [left, right]);
    const forward = relation === "next";
    expect(kinds(view.container)).toEqual(
      forward ? ["Depends on 1", "Next 1"] : ["Previous 1", "Depends on 1"],
    );
    expect(view.container.querySelectorAll(".tb-card-rel")).toHaveLength(2);
    view.unmount();
    const back = mount(right, undefined, false, [left, right]);
    expect(kinds(back.container)).toEqual(
      forward ? ["Previous 1", "Blocks 1"] : ["Next 1", "Blocks 1"],
    );
    window.history.replaceState({}, "", "/");
  },
);
it.each([0, 1.25])("always marks actual cost %s and explains pricing", (amount) => {
  const { container } = mount({
    ...task,
    "omnigent.ai:sourceDisplay": {
      version: 1,
      sessions: [
        { ...sessions[0], cost: { amount, kind: "actual", sourceLabel: "Source pricing" } },
      ],
    },
  });
  expect(container.querySelector(".tb-dc-money.actual i")?.textContent).toBe("Actual");
  expect(container.querySelector(".tb-dc-money")?.getAttribute("title")).toContain(
    "Source pricing",
  );
  expect(container.querySelector(".tb-dc-money")?.textContent).toContain(`$${amount.toFixed(2)}`);
});
it("marks mixed known and unknown estimated nodes and retains missing-price information", () => {
  const { container } = mount();
  expect(container.querySelector(".tb-dc-money.estimate i")?.textContent).toBe("Est.");
  expect(container.querySelector(".tb-dc-money")?.getAttribute("title")).toContain("4 unpriced");
  expect(container.querySelector(".tb-dc-money")?.getAttribute("title")).toContain("token");
});
it("shares full-board collision colours even without sessions, and separates logo treatments", () => {
  const make = (uid: string, group: string): BoardTask => ({
    ...task,
    uid,
    "omnigent.ai:sourceDisplay": {
      ...task["omnigent.ai:sourceDisplay"]!,
      identity: { key: uid, label: uid, groupId: group, groupBadge: "G" },
      sessions: sessions.map((item) => ({
        ...item,
        id: uid + item.id,
        task: { source: "example", uid },
      })),
    },
  });
  const first = make("first", "a"),
    second = make("second", "m");
  // These group hashes collide in the twelve-colour palette.
  const all = [first, second];
  const colors = boardGroupColors(all);
  expect(colors.get(JSON.stringify(["example", "first"]))).not.toBe(
    colors.get(JSON.stringify(["example", "second"])),
  );
  const { container, unmount } = mount(second, undefined, false, all);
  expect(container.querySelector<HTMLElement>(".tb-dc-group-badge")?.style.background).toBe(
    "rgb(0, 145, 200)",
  );
  expect(boardSessionRows(all, []).find((row) => row.task?.uid === "second")?.color).toBe(
    colors.get(JSON.stringify(["example", "second"])),
  );
  expect(
    container.querySelector(".tb-dc-who .tb-agent-logo:not(.compact) svg")?.getAttribute("width"),
  ).toBe("18");
  expect(
    container.querySelector(".tb-dc-axis .tb-agent-logo.compact svg")?.getAttribute("width"),
  ).toBe("11");
  expect(container.querySelectorAll(".tb-card-sessions li").length).toBeGreaterThan(0);
  unmount();
  const empty = {
    ...second,
    "omnigent.ai:sourceDisplay": { ...second["omnigent.ai:sourceDisplay"]!, sessions: [] },
  };
  const view = mount(empty, undefined, false, [first, empty]);
  expect(view.container.querySelector<HTMLElement>(".tb-dc-group-badge")?.style.background).toBe(
    "rgb(0, 145, 200)",
  );
});
it.each([undefined, "session-0"])(
  "shows tool name, elapsed and cap at source asOf in context %s",
  (selected) => {
    const tool = {
      id: "tool",
      name: "shell",
      label: "Run checks",
      startedAt: "2026-11-12T03:50:00Z",
      limitSeconds: 1200,
    };
    const current = {
      ...task,
      "omnigent.ai:sourceDisplay": { version: 1 as const, sessions: [{ ...sessions[0], tool }] },
    };
    const { container, unmount } = mount(current, selected);
    expect(container.querySelector(".tb-dc-tool")?.textContent).toBe(
      "Run checks (shell) running 10 min, limit 20 min",
    );
    unmount();
    const noCap = {
      ...current,
      "omnigent.ai:sourceDisplay": {
        version: 1 as const,
        sessions: [{ ...sessions[0], tool: { ...tool, limitSeconds: undefined } }],
      },
    };
    const next = mount(noCap, selected);
    expect(next.container.querySelector(".tb-dc-tool")?.textContent).toBe(
      "Run checks (shell) running 10 min",
    );
    next.unmount();
    mount(
      {
        ...current,
        "omnigent.ai:sourceDisplay": {
          version: 1,
          sessions: [{ ...sessions[0], tool: { ...tool, limitSeconds: 300 } }],
        },
      },
      selected,
    );
    expect(document.querySelector(".tb-dc-tool")).toBeNull();
  },
);

it("uses the native tool tuple and live clock instead of the older source tool", () => {
  vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-11-12T05:00:00Z"));
  const tool = {
    id: "old",
    name: "old-tool",
    label: "Source work",
    startedAt: "2026-11-12T03:50:00Z",
  };
  const current = {
    ...task,
    "omnigent.ai:sourceDisplay": { version: 1 as const, sessions: [{ ...sessions[0], tool }] },
  };
  const { container } = mount(current, "session-0", [
    {
      id: "session-0",
      status: "running",
      updated_at: Date.now() / 1000,
      current_tool: {
        id: "native",
        name: "native-shell",
        label: "Native work",
        startedAt: "2026-11-12T04:50:00Z",
        limitSeconds: 1200,
      },
    },
  ]);
  expect(container.querySelector(".tb-dc-tool")?.textContent).toBe(
    "Native work (native-shell) running 10 min, limit 20 min",
  );
  expect(screen.queryByText(/Source work/)).toBeNull();
  vi.restoreAllMocks();
});

it("shows file short names, deduplicates paths, folds old versions and reports clipboard success or failure", async () => {
  const { TaskSourceDetails } = await import("./TaskSourceDetails");
  const path = "/opt/work/task-placement.html";
  const previous = "/opt/work/versions/task-placement.md";
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  render(
    <TaskSourceDetails
      display={{
        version: 1,
        rows: [
          { id: "path-0", label: "Design", value: path, file: { name: "task placement" } },
          { id: "path-1", label: "Design", value: path },
          {
            id: "artifact-previous",
            label: "Design",
            value: previous,
            file: { name: "task placement", archived: true, versionLabel: "v1" },
          },
          { id: "reference", label: "Reference", value: "ENG-42", monospace: true },
          { id: "event_age", label: "Snapshot event age", value: "12345" },
        ],
      }}
    />,
  );
  const file = screen.getByTitle(`Unknown host:${path}`);
  expect(file.textContent).toContain("task placement");
  expect(screen.getAllByTitle(`Unknown host:${path}`)).toHaveLength(1);
  expect(screen.getByText("ENG-42").closest("dd")?.className).toBe("tb-source-monospace");
  expect(screen.queryByText("Snapshot event age")).toBeNull();
  expect(screen.queryByTitle(`Unknown host:${previous}`)).toBeNull();
  fireEvent.click(file);
  await screen.findByText("Copied");
  expect(writeText).toHaveBeenCalledWith(`Unknown host:${path}`);
  writeText.mockRejectedValueOnce(Error("denied"));
  fireEvent.click(file);
  await screen.findByText("Copy failed — try again");
  fireEvent.click(screen.getByRole("button", { name: "Older versions (1)" }));
  expect(within(screen.getByTitle(`Unknown host:${previous}`)).getByText("v1")).toBeTruthy();
});

it("activates artifact copy by keyboard and hides placeholder path actions", async () => {
  const { TaskSourceDetails } = await import("./TaskSourceDetails");
  const user = userEvent.setup();
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  const path = "/opt/work/omnigent/fork/example/design.html";
  const { container } = render(
    <TaskSourceDetails
      display={{
        version: 1,
        rows: [
          { id: "path-0", label: "Design", value: "—" },
          { id: "path-1", label: "Design", value: path },
        ],
      }}
    />,
  );
  expect(container.querySelectorAll(".tb-file")).toHaveLength(1);
  await user.tab();
  expect(screen.getByRole("textbox", { name: "Search files" })).toHaveFocus();
  await user.tab();
  expect(document.activeElement).toBe(screen.getByTitle(`Unknown host:${path}`));
  await user.keyboard("{Enter}");
  await screen.findByText("Copied");
  expect(writeText).toHaveBeenCalledWith(`Unknown host:${path}`);
  await user.keyboard(" ");
  expect(writeText).toHaveBeenCalledTimes(2);
});

it("offers a file check only on a known host and copies the full host", async () => {
  const { TaskSourceDetails } = await import("./TaskSourceDetails");
  const host = "workstation.example.test";
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  render(
    <MemoryRouter>
      <TaskSourceDetails
        aliases={{ "station-id": "bench" }}
        hosts={[{ host_id: "station-id", name: host }]}
        openSessions={new Map([[host, "linked"]])}
        fallbackHost="desk.example.test"
        display={{
          version: 1,
          rows: [
            { id: "path-0", label: "Notes", value: "/workspace/notes.md", file: { host } },
            { id: "path-1", label: "Notes", value: "/workspace/notes.md" },
          ],
        }}
      />
    </MemoryRouter>,
  );
  // The panel link appears only after a click checks the file (taskFileState.test.tsx).
  expect(screen.queryByRole("link", { name: "Open file in panel" })).toBeNull();
  expect(screen.getAllByRole("button", { name: "Open" })).toHaveLength(1);
  const matching = screen.getByTitle(`${host}:/workspace/notes.md`);
  expect(within(matching).getByText("bench")).toHaveAttribute("title", host);
  expect(screen.getByTitle("desk.example.test:/workspace/notes.md")).toBeTruthy();
  fireEvent.click(matching);
  await screen.findByText("Copied");
  expect(writeText).toHaveBeenCalledWith(`${host}:/workspace/notes.md`);
});

it("keeps the indexed mirrored request after loading detail and rejects file links on stale placement", () => {
  const current = {
    ...task,
    "omnigent.ai:sourceDisplay": {
      ...task["omnigent.ai:sourceDisplay"]!,
      sessions: [{ ...sessions[0], host: "station.example.test" }],
      rows: [
        {
          id: "file",
          label: "Notes",
          value: "/workspace/a.md",
          file: { host: "station.example.test" },
        },
        {
          id: "other",
          label: "Notes",
          value: "/workspace/b.md",
          file: { host: "other.example.test" },
        },
      ],
    },
  };
  const list: BoardSession[] = [
    {
      id: "session-0",
      status: "running",
      host_id: "station",
      hostObservation: { hostId: "station", runnerOnline: true, hostOnline: true },
      pending_approval_ids: ["question"],
      pending_elicitations: [
        {
          elicitation_id: "question",
          params: { message: "Continue?", target_session_id: "child" },
        },
      ],
    },
    {
      id: "child",
      status: "waiting",
      parent_session_id: "session-0",
      pending_approval_ids: ["question"],
    },
  ];
  detailRows.rows = [
    {
      id: "session-0",
      status: "running",
      host_id: "other",
      runner_online: null,
      host_online: null,
      pending_elicitations: [],
    },
  ];
  mount(current, undefined, list, [current], true);
  expect(screen.getByRole("link", { name: "Go to request" })).toHaveAttribute(
    "href",
    "/c/child?elicitation=question",
  );
  expect(screen.queryByRole("link", { name: "Open file in panel" })).toBeNull();
  expect(screen.getByTitle("station.example.test:/workspace/a.md")).toBeTruthy();
  expect(screen.getByTitle("other.example.test:/workspace/b.md")).toBeTruthy();
});
it("does not open files via an explicitly disconnected session after fetching detail", () => {
  const current = {
    ...task,
    "omnigent.ai:sourceDisplay": {
      ...task["omnigent.ai:sourceDisplay"]!,
      sessions: [{ ...sessions[0], host: "station.example.test" }],
      rows: [
        {
          id: "file",
          label: "Notes",
          value: "/workspace/a.md",
          file: { host: "station.example.test" },
        },
      ],
    },
  };
  detailRows.rows = [
    {
      id: "session-0",
      status: "running",
      host_id: "station",
      runner_online: null,
      host_online: null,
    },
  ];
  mount(
    current,
    undefined,
    [
      {
        id: "session-0",
        status: "running",
        host_id: "station",
        hostObservation: { hostId: "station", runnerOnline: false, hostOnline: false },
      },
    ],
    [current],
    true,
  );
  expect(screen.queryByRole("link", { name: "Open file in panel" })).toBeNull();
  expect(screen.getByTitle("station.example.test:/workspace/a.md")).toBeTruthy();
});

it("clips wide key and series in header while visibly showing full text and description in card", () => {
  const longKey = "网站首页改版第二阶段-导航";
  const longSeries = "任务看板重设计第四步骤扩展";
  const wideTask = {
    ...task,
    "omnigent.ai:key": longKey,
    "omnigent.ai:group": {
      id: "ser-wide",
      name: longSeries,
      description: "Full series description text",
    },
    "omnigent.ai:sourceDisplay": {
      ...task["omnigent.ai:sourceDisplay"]!,
      identity: {
        ...task["omnigent.ai:sourceDisplay"]!.identity!,
        key: longKey,
        groupLabel: longSeries,
      },
    },
  };
  mount(wideTask, undefined, [], [wideTask], true);
  expect(screen.getByText("网站首页改版第二阶…")).toBeVisible();
  expect(screen.getAllByText("任务看板重设计第四…").length).toBeGreaterThan(0);
  expect(screen.getByText(longKey)).toBeVisible();
  expect(screen.getByText(longSeries)).toBeVisible();
  expect(screen.getByText("Full series description text")).toBeVisible();
});

it("preserves explicit hex-like user key and series labels in the card", () => {
  const hexLabel = "0123456789abcdef";
  const hexTask = {
    ...task,
    "omnigent.ai:key": hexLabel,
    "omnigent.ai:group": { id: "ser-hex", name: hexLabel },
    "omnigent.ai:sourceDisplay": {
      ...task["omnigent.ai:sourceDisplay"]!,
      identity: {
        ...task["omnigent.ai:sourceDisplay"]!.identity!,
        key: hexLabel,
        groupLabel: hexLabel,
      },
    },
  };
  mount(hexTask, undefined, [], [hexTask], true);
  expect(screen.getAllByText(hexLabel).length).toBeGreaterThanOrEqual(2);
});

it("renders close-time checklist snapshot on closed native cards and percent fallback on reported cards", () => {
  const closedNative: BoardTask = {
    uid: "native-done",
    title: "Closed native work",
    progress: "completed",
    "omnigent.ai:source": "native",
    "omnigent.ai:history": [
      {
        id: "close-1",
        time: "2026-12-08T05:00:00Z",
        kind: "closed",
        checklist: [
          { id: "c1", text: "Unit checks green", done: true, state: "done", evidence: "ok" },
          { id: "c2", text: "Follow-up doc", done: false, state: "open", evidence: null },
        ],
      },
    ],
  };
  mount(closedNative, undefined, false, [closedNative]);
  const block = screen.getByRole("region", { name: "Checklist at close" });
  expect(within(block).getByText("1/2")).toBeTruthy();
  expect(within(block).getByText("Unit checks green")).toBeTruthy();
  expect(within(block).getByText("ok")).toBeTruthy();
  expect(within(block).getByText("Follow-up doc")).toBeTruthy();

  cleanup();
  const emptyCloseNative: BoardTask = {
    uid: "native-empty",
    title: "Closed native with empty list",
    progress: "completed",
    "omnigent.ai:source": "native",
    "omnigent.ai:history": [
      { id: "close-2", time: "2026-12-08T05:00:00Z", kind: "closed", checklist: [] },
    ],
  };
  mount(emptyCloseNative, undefined, false, [emptyCloseNative]);
  expect(
    within(screen.getByRole("region", { name: "Checklist at close" })).getByText(
      "No checklist items at close.",
    ),
  ).toBeTruthy();

  cleanup();
  const percentOnlyReported: BoardTask = {
    uid: "rep-pct",
    title: "Legacy reporter task",
    progress: "in-process",
    percentComplete: 75,
    "omnigent.ai:source": "example",
  };
  mount(percentOnlyReported, undefined, false, [percentOnlyReported]);
  expect(
    within(screen.getByRole("region", { name: "Checklist" })).getByText(
      "75% complete; the source does not send checklist items.",
    ),
  ).toBeTruthy();
});

it("renders the recorded note, opens the stopped session, and links to archived transcripts", () => {
  const stoppedTask: BoardTask = {
    uid: "t-wait-stopped",
    title: "Stopped with note",
    progress: "in-process",
    "omnigent.ai:source": "native",
    "omnigent.ai:waiting": {
      on: "user",
      note: "Check deploy config",
      since: "2026-11-12T01:00:00Z",
    },
    "omnigent.ai:workedBy": [{ session: "session-stopped", from: "2026-11-12T00:00:00Z" }],
  };
  const stoppedSession: BoardSession = {
    id: "session-stopped",
    title: "Stopped worker",
    status: "idle",
    liveness: "stopped",
    idle_since: Date.parse("2026-11-12T03:00:00Z") / 1000,
    updated_at: Date.parse("2026-11-12T03:00:00Z") / 1000,
    host_online: true,
    runner_online: true,
  } as BoardSession;
  const archivedSession: BoardSession = {
    id: "session-arch",
    title: "Archived worker",
    status: "archived",
    archived: true,
    archived_at: Date.parse("2026-11-11T04:00:00Z") / 1000,
    updated_at: Date.parse("2026-11-11T04:00:00Z") / 1000,
  } as BoardSession;
  const stoppedDisplay: DisplaySession = {
    id: "session-stopped",
    task: { source: "native", uid: "t-wait-stopped" },
    role: "root",
    agentId: "codex",
    label: "Codex",
    title: "Stopped worker",
    status: "idle",
    createdAt: "2026-11-12T00:00:00Z",
    lastActivityAt: "2026-11-12T03:00:00Z",
  };
  const archivedDisplay: DisplaySession = {
    id: "session-arch",
    task: { source: "native", uid: "t-wait-stopped" },
    role: "root",
    agentId: "codex",
    label: "Codex",
    title: "Archived worker",
    status: "archived",
    createdAt: "2026-11-11T00:00:00Z",
    lastActivityAt: "2026-11-11T04:00:00Z",
    archivedAt: "2026-11-11T04:00:00Z",
  };
  const onOpenSession = vi.fn();
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <TaskBoardDetail
          inSidePanel
          task={{
            ...stoppedTask,
            "omnigent.ai:workedBy": [
              { session: "session-stopped", from: "2026-11-12T00:00:00Z" },
              { session: "session-arch", from: "2026-11-11T00:00:00Z", to: "2026-11-11T04:00:00Z" },
            ],
            "omnigent.ai:sourceDisplay": {
              version: 1,
              sessions: [stoppedDisplay, archivedDisplay],
            },
          }}
          tasks={[stoppedTask]}
          sessions={[stoppedSession, archivedSession]}
          onSelect={() => {}}
          onClose={() => {}}
          onOpenSession={onOpenSession}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  // Recorded pending note block + View stopped session opens overlay session card.
  expect(screen.getByText("Recorded pending note")).toBeTruthy();
  expect(screen.getByText("Check deploy config")).toBeTruthy();
  expect(screen.getByText("Task has pending note")).toBeTruthy();
  expect(screen.queryByText(/Not counted in any board numbers/i)).toBeNull();
  expect(screen.getByRole("button", { name: "Clear note" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: /Open stopped session/i }));
  expect(onOpenSession).toHaveBeenCalledWith("session-stopped");

  // Linked archived session offers View transcript link.
  expect(screen.getByRole("link", { name: /View transcript/i })).toHaveAttribute(
    "href",
    expect.stringContaining("session-arch"),
  );

  // An unlisted older (>72h) archived session (32-hex, dashed UUID, and legacy conv_ prefix)
  // requests its canonical 32-hex ID via useBoardSessionDetails and renders View transcript.
  cleanup();
  const oldHexId = "0123456789abcdef0123456789abcdef";
  const dashedId = "01234567-89ab-cdef-0123-456789abcdef";
  const prefixedHex = "fedcba9876543210fedcba9876543210";
  const prefixedId = `conv_${prefixedHex}`;
  detailRows.rows = [
    {
      ...archivedSession,
      id: oldHexId,
      title: "Older archived detail",
    },
    {
      ...archivedSession,
      id: prefixedHex,
      title: "Legacy prefixed archived detail",
    },
  ];
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <TaskBoardDetail
          inSidePanel
          task={{
            ...stoppedTask,
            "omnigent.ai:waiting": undefined,
            "omnigent.ai:workedBy": [
              {
                session: dashedId,
                from: "2026-11-01T00:00:00Z",
                to: "2026-11-01T02:00:00Z",
              },
              {
                session: prefixedId,
                from: "2026-11-01T03:00:00Z",
                to: "2026-11-01T04:00:00Z",
              },
            ],
            "omnigent.ai:sourceDisplay": undefined,
          }}
          tasks={[stoppedTask]}
          sessions={[]}
          onSelect={() => {}}
          onClose={() => {}}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const transcriptLinks = screen.getAllByRole("link", { name: /View transcript/i });
  expect(transcriptLinks.some((el) => el.getAttribute("href")?.includes(oldHexId))).toBe(true);
  expect(transcriptLinks.some((el) => el.getAttribute("href")?.includes(prefixedHex))).toBe(true);
  detailRows.rows = [];

  // boardMark="closed" or "shelved" aligns header state, lifecycle, and state block.
  cleanup();
  const { container: closedContainer } = render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <TaskBoardDetail
          inSidePanel
          task={stoppedTask}
          tasks={[stoppedTask]}
          sessions={[]}
          boardMark="closed"
          onSelect={() => {}}
          onClose={() => {}}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(closedContainer.querySelector(".tb-dc-header .tb-dc-pill")).toHaveTextContent("Completed");
  expect(closedContainer.querySelector(".tb-card-state")).toHaveTextContent("Closed");

  cleanup();
  const { container: shelvedContainer } = render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <TaskBoardDetail
          inSidePanel
          task={stoppedTask}
          tasks={[stoppedTask]}
          sessions={[]}
          boardMark="shelved"
          onSelect={() => {}}
          onClose={() => {}}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(shelvedContainer.querySelector(".tb-dc-header .tb-dc-pill")).toHaveTextContent("Shelved");
  expect(shelvedContainer.querySelector(".tb-card-state")).toHaveTextContent("Shelved");

  // When a task has neither a live nor a stopped session, show Not counted notice + New session + Clear note.
  cleanup();
  const loneWaiting: BoardTask = {
    uid: "t-lone-wait",
    title: "Unbacked note",
    progress: "in-process",
    "omnigent.ai:source": "native",
    "omnigent.ai:waiting": {
      on: "user",
      note: "Decide alone",
      since: "2026-11-10T01:00:00Z",
    },
  };
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <TaskBoardDetail
          inSidePanel
          task={loneWaiting}
          tasks={[loneWaiting]}
          sessions={[]}
          onSelect={() => {}}
          onClose={() => {}}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByText("Recorded pending note")).toBeTruthy();
  expect(screen.queryByText(/Not counted in any board numbers/i)).toBeNull();
  expect(screen.getByRole("button", { name: /Handle in new session/i })).toBeTruthy();
  expect(screen.getByRole("button", { name: /Clear note/i })).toBeTruthy();
});

it.each(["running", "stopped"] as const)(
  "clears a native waiting note while a linked session is %s",
  async (liveness) => {
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async () => Response.json({}));
    try {
      const current: BoardTask = {
        uid: "waiting-task",
        title: "Review changes",
        progress: "in-process",
        "omnigent.ai:source": "native",
        "omnigent.ai:waiting": { on: "user", since: "2026-11-12T03:00:00Z", note: "Confirm scope" },
        "omnigent.ai:workedBy": [{ session: "linked-worker", from: "2026-11-12T02:00:00Z" }],
      };
      const linked: BoardSession = {
        id: "linked-worker",
        title: "Linked worker",
        status: liveness === "running" ? "running" : "idle",
        liveness,
        updated_at: Date.now() / 1000,
      };
      mount(current, undefined, [linked], [current], true);
      const note = screen.getByRole("note", { name: "Recorded pending note" });
      expect(within(note).getByText("Confirm scope")).toBeVisible();
      expect(within(note).queryByRole("button", { name: "Handle in new session" })).toBeNull();
      fireEvent.click(within(note).getByRole("button", { name: "Clear note" }));
      await waitFor(() =>
        expect(fetchSpy).toHaveBeenCalledWith(
          "/v1/me/tasks/native?uid=waiting-task",
          expect.objectContaining({ method: "PATCH", body: JSON.stringify({ waiting: null }) }),
        ),
      );
    } finally {
      fetchSpy.mockRestore();
    }
  },
);
