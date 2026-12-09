import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { TaskBoardRoutes } from "./TaskBoardRoutes";
import { taskScopeGroupId, taskScopeProjectKey } from "./taskBoardTreeModel";
import { makeFollowScopeId } from "./taskBoardFollowsData";
import { useBoardFilters } from "./BoardFilterBar";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { useBoardPreferences } from "./taskBoardPreferences";
import type { BoardTask } from "./taskBoardData";

const NOW = Date.parse("2026-12-09T12:00:00Z");
const NOW_ISO = new Date(NOW).toISOString();

const mocks = vi.hoisted(() => ({
  info: { task_board_enabled: true } as { task_board_enabled: boolean },
  fetch: vi.fn(),
}));

vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => mocks.info }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (...args: unknown[]) => mocks.fetch(...args),
}));

const clients: QueryClient[] = [];

beforeEach(() => {
  localStorage.clear();
  mocks.info = { task_board_enabled: true };
  mocks.fetch.mockReset();
  vi.spyOn(Date, "now").mockReturnValue(NOW);
});

afterEach(() => {
  cleanup();
  clients.forEach((client) => client.clear());
  clients.length = 0;
  vi.restoreAllMocks();
});

function makeTask(uid: string, extra: Partial<BoardTask> = {}): BoardTask {
  return {
    uid,
    title: `Task ${uid}`,
    progress: "in-process",
    updated: new Date(NOW - 3600_000).toISOString(),
    "omnigent.ai:source": "feed",
    "omnigent.ai:project": "proj-alpha",
    "omnigent.ai:group": { id: "SER-A", name: "Series Alpha" },
    ...extra,
  };
}

function Harness() {
  const filters = useBoardFilters();
  const [preferences, updatePreferences] = useBoardPreferences();
  const sidePanel = useBoardSidePanel();
  const boardControls = { ...filters, sidePanel, preferences, updatePreferences };
  return (
    <>
      <TaskBoardRoutes boardControls={boardControls} sessions={[]} onSelect={vi.fn()} />
      <SidePanel controller={sidePanel} title="Shared details">
        {null}
      </SidePanel>
    </>
  );
}

function renderTree() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/"]}>
        <Harness />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("TaskBoardRoutes S8 follows and auto-unfollow notices", () => {
  it("shows Following first in the tree and toggles follow via PUT / DELETE", async () => {
    const followsState: {
      scope_kind: "project" | "series";
      scope_id: string;
      project_key: string;
      group_id: string | null;
      label: string | null;
      project_label: string | null;
      created_at: string;
      keep_until_new: boolean;
    }[] = [];
    const calls: { method: string; url: string; body?: string }[] = [];

    mocks.fetch.mockImplementation(async (raw: string, init?: RequestInit) => {
      const url = new URL(raw, "https://example.com");
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ method, url: `${url.pathname}${url.search}`, body: init?.body as string });

      if (url.pathname === "/v1/me/tasks/follows") {
        if (method === "GET") {
          return Response.json({ follows: followsState, notices: [] });
        }
        if (method === "PUT") {
          const payload = JSON.parse(String(init?.body ?? "{}")) as {
            scope_kind: "project" | "series";
            scope_id: string;
            keep_until_new?: boolean;
          };
          const [project_key, group_id] =
            payload.scope_kind === "series"
              ? payload.scope_id.split("|")
              : [payload.scope_id, null];
          const entry = {
            scope_kind: payload.scope_kind,
            scope_id: payload.scope_id,
            project_key,
            group_id,
            label: payload.scope_kind === "project" ? "Alpha Workspace" : "Series Alpha",
            project_label: "Alpha Workspace",
            created_at: NOW_ISO,
            keep_until_new: Boolean(payload.keep_until_new),
          };
          const idx = followsState.findIndex(
            (f) => f.scope_kind === entry.scope_kind && f.scope_id === entry.scope_id,
          );
          if (idx >= 0) followsState[idx] = entry;
          else followsState.push(entry);
          return Response.json(entry);
        }
        if (method === "DELETE") {
          const kind = url.searchParams.get("scope_kind");
          const id = url.searchParams.get("scope_id");
          const idx = followsState.findIndex((f) => f.scope_kind === kind && f.scope_id === id);
          if (idx >= 0) followsState.splice(idx, 1);
          return new Response(null, { status: 204 });
        }
      }

      if (url.pathname === "/v1/me/tasks/tree") {
        return Response.json({
          asOf: NOW_ISO,
          openProject: url.searchParams.get("project"),
          openGroup: url.searchParams.get("group"),
          projects: [
            {
              key: "proj-alpha",
              name: "Alpha Workspace",
              open: 1,
              activeOpen: 1,
              shelved: 0,
              now: 1,
              wait: 0,
              run: 1,
              nowComputed: true,
              series: [
                {
                  id: "SER-A",
                  name: "Series Alpha",
                  open: 1,
                  activeOpen: 1,
                  shelved: 0,
                  now: 1,
                  wait: 0,
                  run: 1,
                },
              ],
            },
          ],
          seriesDone: null,
        });
      }

      if (url.pathname === "/v1/me/tasks") {
        return Response.json({
          "@type": "Group",
          entries: [makeTask("t-1")],
        });
      }

      return Response.json({});
    });

    renderTree();

    const followsSlot = await screen.findByRole("region", { name: "Following" });
    expect(within(followsSlot).getByText(/No followed items yet/i)).toBeTruthy();

    // Star the project in the tree -> PUT /v1/me/tasks/follows
    const followBtn = screen.getByTitle("Follow Alpha Workspace");
    fireEvent.click(followBtn);

    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.method === "PUT" &&
            c.url === "/v1/me/tasks/follows" &&
            c.body?.includes('"scope_kind":"project"') &&
            c.body?.includes('"scope_id":"proj-alpha"'),
        ),
      ).toBe(true);
    });

    await waitFor(() => {
      expect(within(followsSlot).getByRole("button", { name: /Alpha Workspace/ })).toBeTruthy();
    });

    // Unfollow from the star button -> DELETE /v1/me/tasks/follows
    const unfollowBtn = screen.getAllByTitle("Unfollow Alpha Workspace")[0];
    fireEvent.click(unfollowBtn);

    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.method === "DELETE" &&
            c.url.includes("/v1/me/tasks/follows") &&
            c.url.includes("scope_kind=project") &&
            c.url.includes("scope_id=proj-alpha"),
        ),
      ).toBe(true);
    });
  });

  it("renders a one-shot auto-unfollow notice even with 0 open projects, acks once, and supports Undo", async () => {
    let pendingNotices = [
      {
        id: "notice-1",
        time: NOW_ISO,
        scope_kind: "series" as const,
        scope_id: "proj-alpha|SER-A",
        project_key: "proj-alpha",
        group_id: "SER-A",
        label: "Series Alpha",
        project_label: "Alpha Workspace",
      },
    ];
    const followsState: Record<string, unknown>[] = [];
    const calls: { method: string; url: string; body?: string }[] = [];
    let statusMountedOnFirstDelete: boolean | null = null;

    mocks.fetch.mockImplementation(async (raw: string, init?: RequestInit) => {
      const url = new URL(raw, "https://example.com");
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ method, url: `${url.pathname}${url.search}`, body: init?.body as string });

      if (url.pathname === "/v1/me/tasks/follows") {
        if (method === "GET") {
          return Response.json({ follows: followsState, notices: pendingNotices });
        }
        if (method === "PUT") {
          const payload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
          const entry = {
            ...payload,
            project_key: "proj-alpha",
            group_id: "SER-A",
            label: "Series Alpha",
            project_label: "Alpha Workspace",
            created_at: NOW_ISO,
          };
          followsState.push(entry);
          pendingNotices = [];
          return Response.json(entry);
        }
        if (method === "DELETE") {
          const noticeId = url.searchParams.get("notice_id");
          if (statusMountedOnFirstDelete === null) {
            statusMountedOnFirstDelete = document.querySelector('[role="status"]') !== null;
          }
          if (noticeId) {
            pendingNotices = pendingNotices.filter((n) => n.id !== noticeId);
          }
          return new Response(null, { status: 204 });
        }
      }
      if (url.pathname === "/v1/me/tasks/tree") {
        return Response.json({
          asOf: NOW_ISO,
          openProject: null,
          openGroup: null,
          projects: [],
          seriesDone: null,
        });
      }
      return Response.json({ "@type": "Group", entries: [] });
    });

    renderTree();

    // Notice renders even though projects is empty, and fires one-shot ack DELETE?notice_id=notice-1.
    const notice = await screen.findByText(/Series Alpha.*unfollowed automatically/i);
    expect(notice).toBeTruthy();

    await waitFor(() => {
      expect(
        calls.some(
          (c) => c.method === "DELETE" && c.url === "/v1/me/tasks/follows?notice_id=notice-1",
        ),
      ).toBe(true);
    });
    expect(statusMountedOnFirstDelete).toBe(true);

    // Clicking Undo sends PUT with keep_until_new: true and hides the notice.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));

    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.method === "PUT" &&
            c.url === "/v1/me/tasks/follows" &&
            c.body?.includes('"keep_until_new":true'),
        ),
      ).toBe(true);
    });

    await waitFor(() => {
      expect(screen.queryByText(/Series Alpha.*unfollowed automatically/i)).toBeNull();
    });
  });

  it("defers server notice ack while tree errors and keeps failed manual dismiss retryable", async () => {
    let failTree = true;
    let failDeleteCount = 2;
    const calls: { method: string; url: string }[] = [];

    mocks.fetch.mockImplementation(async (raw: string, init?: RequestInit) => {
      const url = new URL(raw, "https://example.com");
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ method, url: `${url.pathname}${url.search}` });

      if (url.pathname === "/v1/me/tasks/follows") {
        if (method === "GET") {
          return Response.json({
            follows: [],
            notices: [
              {
                id: "notice-defer-1",
                time: NOW_ISO,
                scope_kind: "series",
                scope_id: "proj-alpha|SER-A",
                project_key: "proj-alpha",
                group_id: "SER-A",
                label: "Series Alpha",
                project_label: "Alpha Workspace",
              },
            ],
          });
        }
        if (method === "DELETE") {
          if (failDeleteCount > 0) {
            failDeleteCount -= 1;
            return new Response(null, { status: 500 });
          }
          return new Response(null, { status: 204 });
        }
      }
      if (url.pathname === "/v1/me/tasks/tree") {
        if (failTree) {
          return new Response(null, { status: 503 });
        }
        return Response.json({
          asOf: NOW_ISO,
          openProject: null,
          openGroup: null,
          projects: [],
          seriesDone: null,
        });
      }
      return Response.json({ "@type": "Group", entries: [] });
    });

    renderTree();

    // While tree is in error state, notice MUST NOT be acknowledged/deleted on the server.
    expect(await screen.findByText(/Could not load/i)).toBeTruthy();
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);

    // Retry tree -> now tree renders, notice appears, initial background ack fails (500).
    failTree = false;
    fireEvent.click(screen.getByRole("button", { name: /Try again/i }));
    expect(await screen.findByText(/Series Alpha.*unfollowed automatically/i)).toBeTruthy();
    await waitFor(() => {
      expect(calls.filter((c) => c.method === "DELETE").length).toBe(1);
    });

    // First manual dismiss also fails (500) -> notice MUST remain visible for retry.
    const dismissBtn = screen.getByRole("button", { name: "Dismiss notice" });
    fireEvent.click(dismissBtn);
    await waitFor(() => {
      expect(calls.filter((c) => c.method === "DELETE").length).toBe(2);
    });
    expect(screen.getByText(/Series Alpha.*unfollowed automatically/i)).toBeTruthy();

    // Second manual dismiss succeeds (204) -> notice disappears.
    fireEvent.click(screen.getByRole("button", { name: "Dismiss notice" }));
    await waitFor(() => {
      expect(screen.queryByText(/Series Alpha.*unfollowed automatically/i)).toBeNull();
    });
  });

  it("derives canonical series scope for ungrouped native tasks despite compatibility group", () => {
    const ungroupedNative: BoardTask = {
      uid: "n-1",
      title: "Ungrouped native task",
      progress: "in-process",
      updated: NOW_ISO,
      "omnigent.ai:source": "native",
      "omnigent.ai:project": "proj-native",
      "omnigent.ai:group": { id: "proj-native", name: "Native Proj" },
      "omnigent.ai:groupId": "",
    };
    const scopeId = makeFollowScopeId(
      "series",
      taskScopeProjectKey(ungroupedNative),
      taskScopeGroupId(ungroupedNative),
    );
    expect(scopeId).toBe("proj-native|");

    const explicitMatchingGroup: BoardTask = {
      ...ungroupedNative,
      "omnigent.ai:groupId": "proj-native",
    };
    expect(
      makeFollowScopeId(
        "series",
        taskScopeProjectKey(explicitMatchingGroup),
        taskScopeGroupId(explicitMatchingGroup),
      ),
    ).toBe("proj-native|proj-native");
  });
});
