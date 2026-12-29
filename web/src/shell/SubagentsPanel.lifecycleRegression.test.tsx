import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SubagentTaskIndicator } from "@/components/composer/SubagentTaskIndicator";
import { TooltipProvider } from "@/components/ui/tooltip";
import type * as UseAgentCostsModule from "@/hooks/useAgentCosts";
import {
  childSessionsQueryKey,
  type ChildSessionInfo,
  type ChildSessionWire,
} from "@/hooks/useChildSessions";
import { authenticatedFetch } from "@/lib/identity";
import { parseEvent } from "@/lib/sse";
import { writeOpenSubagentsInPanel } from "@/lib/subagentPanelPreferences";
import { handleSessionEvent, initChatStore, useChatStore } from "@/store/chatStore";
import { childStatusText, childStatusTone } from "./ChildStatus";
import { buildGraphLayout } from "./subagentGraphLayout";
import { SubagentPanelOpenerContext } from "./subagentPanelOpener";
import { SubagentsPanel } from "./SubagentsPanel";
import { childStatus } from "./subagentStatus";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  getCurrentUserId: () => "local",
  subscribeIdentity: () => () => {},
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: [{ host_id: "host-1", name: "studio-a" }] }),
}));

vi.mock("@/hooks/useAgentCosts", async (importOriginal) => ({
  ...(await importOriginal<typeof UseAgentCostsModule>()),
  useAgentCosts: () => ({ data: undefined }),
}));

vi.mock("@/hooks/useSession", () => ({
  useSession: (id: string | null | undefined) => ({
    session: id
      ? {
          id,
          agentId: "ag_root",
          agentName: "orchestrator",
          runnerId: null,
          status: "idle",
          createdAt: 0,
          title: null,
          labels: {},
          items: [],
          pendingElicitations: [],
          permissionLevel: 4,
          parentSessionId: null,
          subAgentName: null,
          hostId: "host-1",
        }
      : null,
    isLoading: false,
    error: null,
  }),
}));

vi.mock("@/hooks/useConversations", () => ({
  useStopSession: () => ({
    mutate: vi.fn(),
    isPending: false,
    isError: false,
    error: null,
  }),
}));

vi.mock("./SubagentsGraphView", () => ({
  SubagentsGraphView: () => <div data-testid="mock-subagents-graph" />,
}));

vi.mock("@/components/icons/ClaudeIcon", () => ({
  ClaudeIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="claude" />,
}));
vi.mock("@/components/icons/CodexIcon", () => ({
  CodexIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="codex" />,
}));
vi.mock("@/components/icons/OpenCodeIcon", () => ({
  OpenCodeIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="opencode" />,
}));
vi.mock("@/components/icons/KiroIcon", () => ({
  KiroIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="kiro" />,
}));
vi.mock("@/components/icons/PiIcon", () => ({
  PiIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="pi" />,
}));

const fetchMock = vi.mocked(authenticatedFetch);
const PROJECT_CWD = "/opt/work/omnigent/fork/project";

let activeClient: QueryClient | null = null;

function baseChildFields(id: string) {
  return {
    id,
    title: `worker:${id}`,
    task_summary: null,
    tool: "worker",
    session_name: id,
    labels: {},
    current_task_status: null,
    last_task_error: null,
    busy: false,
    last_message_preview: null,
    pending_elicitations_count: 0,
    host_id: "host-1",
    cwd: PROJECT_CWD,
    created_at: 100,
  };
}

function wireChild(id: string, overrides: Partial<ChildSessionWire> = {}): ChildSessionWire {
  return { ...baseChildFields(id), ...overrides };
}

function cachedInfo(id: string, overrides: Partial<ChildSessionInfo> = {}): ChildSessionInfo {
  return { ...baseChildFields(id), ...overrides };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    statusText: status === 200 ? "OK" : "Error",
    headers: { "Content-Type": "application/json" },
  });
}

function emitWireEvent(rawType: string, data: Record<string, unknown>): void {
  const parsed = parseEvent(rawType, data);
  expect(parsed).not.toBeNull();
  act(() => {
    handleSessionEvent(parsed!);
  });
}

function childRows(container: HTMLElement, id: string): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(
      `[data-testid="subagent-row"][data-child-session-id="${id}"]`,
    ),
  );
}

function expectRowState(
  container: HTMLElement,
  id: string,
  expected: {
    activity: string;
    label: string;
    reasonContains?: string;
    iconClass?: string;
    spins: boolean;
    dimmed: boolean;
    canStop?: boolean;
  },
): HTMLElement {
  const rows = childRows(container, id);
  expect(rows).toHaveLength(1);
  const row = rows[0];
  const avatar = within(row).getByTestId("subagent-status-avatar");
  expect(avatar).toHaveAttribute("data-activity", expected.activity);
  expect(within(row).queryByText(expected.label)).toBeNull();
  const reason = within(row).getByTestId("subagent-status-reason");
  expect(reason).toHaveTextContent(/\S/);
  if (expected.reasonContains !== undefined) {
    expect(reason).toHaveTextContent(expected.reasonContains);
  }
  const accessibleName = `${expected.label}: ${reason.textContent}`;
  expect(avatar).toHaveAttribute("title", accessibleName);
  expect(avatar).toHaveAccessibleName(accessibleName);
  const icon = avatar.querySelector("svg");
  expect(icon).not.toBeNull();
  if (expected.iconClass) {
    expect(icon).toHaveClass(expected.iconClass);
  }
  if (expected.spins) {
    expect(icon).toHaveClass("motion-safe:animate-spin");
  } else {
    expect(icon).not.toHaveClass("motion-safe:animate-spin");
  }
  const titleSpan = within(row).getByText(id);
  if (expected.dimmed) {
    expect(titleSpan).toHaveClass("opacity-60");
  } else {
    expect(titleSpan).not.toHaveClass("opacity-60");
  }
  if (expected.canStop !== undefined) {
    const stopBtn = row.parentElement?.querySelector('[data-testid="stop-subagent"]');
    if (expected.canStop) expect(stopBtn).not.toBeNull();
    else expect(stopBtn).toBeNull();
  }
  return row;
}

function createClient(): QueryClient {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  activeClient = client;
  initChatStore(client);
  return client;
}

function CurrentLocation() {
  const location = useLocation();
  return <output data-testid="current-location">{`${location.pathname}${location.search}`}</output>;
}

function renderLifecycleSurface(
  client: QueryClient,
  options: {
    rootSessionId?: string;
    initialEntry?: string;
    opener?: ((childSessionId: string) => boolean) | null;
  } = {},
) {
  const rootSessionId = options.rootSessionId ?? "conv_parent";
  const initialEntry = options.initialEntry ?? `/c/${rootSessionId}`;
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <TooltipProvider delayDuration={0}>
          <SubagentPanelOpenerContext.Provider value={options.opener ?? null}>
            <SubagentsPanel conversationId={rootSessionId} rootSessionId={rootSessionId} />
            <SubagentTaskIndicator conversationId={rootSessionId} />
            <CurrentLocation />
          </SubagentPanelOpenerContext.Provider>
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  fetchMock.mockReset();
  localStorage.clear();
  useChatStore.setState({ conversationId: "conv_parent", redirectToConversationId: null });
});

afterEach(() => {
  cleanup();
  activeClient?.clear();
  activeClient = null;
  localStorage.clear();
  useChatStore.setState({ conversationId: null, redirectToConversationId: null });
});

describe("SubagentsPanel lifecycle regression (pool_full -> launch_unconfirmed -> running -> finished)", () => {
  it("tracks pool_full -> releasing -> launch_unconfirmed -> /child_activity recovery -> running -> finished with actionable result", async () => {
    const client = createClient();
    const activityCalls: string[] = [];
    const opener = vi.fn(() => true);
    let activityRound = 0;

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        return jsonResponse({
          object: "list",
          data: [
            wireChild("c_flow", {
              busy: false,
              current_task_status: null,
              created_at: 120,
              display_activity: {
                state: "queued",
                queue_reason: "pool_full",
                observed_at_ms: 1000,
              },
            }),
          ],
          has_more: false,
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        activityCalls.push(url);
        activityRound += 1;
        if (activityRound === 1) {
          return jsonResponse({
            c_flow: { state: "queued", queue_reason: "pool_full", observed_at_ms: 1100 },
          });
        }
        return jsonResponse({
          c_flow: { state: "working", observed_at_ms: 4000 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const view = renderLifecycleSurface(client, {
      initialEntry: "/c/conv_parent?file=app.ts&diff=1&message=m1&debug=1",
      opener,
    });

    await waitFor(() => {
      expect(activityCalls).toHaveLength(1);
      expect(client.isFetching()).toBe(0);
    });
    expectRowState(view.container, "c_flow", {
      activity: "queued",
      label: "Queued",
      reasonContains: "Waiting for an available slot",
      iconClass: "lucide-hourglass",
      spins: false,
      dimmed: false,
      canStop: false,
    });
    expect(screen.queryByTestId("subagent-task-pill")).toBeNull();

    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_flow",
      child: {
        id: "c_flow",
        busy: false,
        current_task_status: null,
        display_activity: {
          state: "queued",
          queue_reason: "releasing",
          observed_at_ms: 2000,
        },
      },
    });
    await waitFor(() => {
      expectRowState(view.container, "c_flow", {
        activity: "queued",
        label: "Queued",
        reasonContains: "Starting from queue",
        iconClass: "lucide-hourglass",
        spins: false,
        dimmed: false,
        canStop: false,
      });
    });

    // Hold cleared without running confirmation: honest unverified, never failed or done.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_flow",
      child: {
        id: "c_flow",
        busy: false,
        current_task_status: null,
        last_message_preview: null,
        display_activity: { state: "unverified", observed_at_ms: 3000 },
      },
    });
    await waitFor(() => {
      expectRowState(view.container, "c_flow", {
        activity: "unverified",
        label: "Unverified",
        reasonContains: "Insufficient evidence",
        iconClass: "lucide-circle-question-mark",
        spins: false,
        dimmed: false,
        canStop: false,
      });
    });
    expect(screen.queryByTestId("subagent-task-pill")).toBeNull();
    expect(
      client
        .getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"))
        ?.find((row) => row.id === "c_flow")?.activityRefreshPending,
    ).toBe(true);

    // Next /child_activity poll must still include c_flow and recover it to working.
    await act(async () => {
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    await waitFor(() => {
      expect(activityCalls).toHaveLength(2);
      expect(activityCalls[1]).toBe("/v1/sessions/conv_parent/child_activity?child_id=c_flow");
      expectRowState(view.container, "c_flow", {
        activity: "working",
        label: "Working",
        reasonContains: "Active work",
        iconClass: "lucide-loader-circle",
        spins: true,
        dimmed: false,
        canStop: false,
      });
    });

    // Live SSE running edge updates busy=true, indicator count, and graph edge animation.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_flow",
      child: {
        id: "c_flow",
        busy: true,
        current_task_status: "in_progress",
        display_activity: { state: "working", observed_at_ms: 4500 },
      },
    });
    await waitFor(() => {
      expectRowState(view.container, "c_flow", {
        activity: "working",
        label: "Working",
        reasonContains: "Active work",
        iconClass: "lucide-loader-circle",
        spins: true,
        dimmed: false,
        canStop: true,
      });
      const pill = screen.getByTestId("subagent-task-pill");
      expect(pill).toHaveAttribute("data-state", "active");
      expect(pill).toHaveAccessibleName("1 sub-agent: 1 active");
    });
    const runningCached =
      client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent")) ?? [];
    const runningLayout = buildGraphLayout(
      "conv_parent",
      "main",
      "idle",
      "Idle",
      null,
      new Map([["conv_parent", runningCached]]),
      "conv_parent",
    );
    expect(runningLayout.nodes.find((node) => node.id === "c_flow")?.data.activity).toBe("working");
    expect(runningLayout.edges.find((edge) => edge.target === "c_flow")?.animated).toBe(true);

    // Finished state carries actionable last_message_preview and click-to-open navigation.
    const summary = "Verified 4 focused checks; patch ready for review.";
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_flow",
      child: {
        id: "c_flow",
        busy: false,
        current_task_status: "completed",
        last_message_preview: summary,
        display_activity: { state: "done", observed_at_ms: 5000 },
      },
    });
    const finishedRow = await waitFor(() =>
      expectRowState(view.container, "c_flow", {
        activity: "done",
        label: "Done",
        reasonContains: "Turn delivered",
        iconClass: "lucide-check",
        spins: false,
        dimmed: true,
        canStop: false,
      }),
    );
    expect(screen.queryByTestId("subagent-task-pill")).toBeNull();
    fireEvent.focus(finishedRow);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(summary);

    const doneCached =
      client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent")) ?? [];
    const doneLayout = buildGraphLayout(
      "conv_parent",
      "main",
      "idle",
      "Idle",
      null,
      new Map([["conv_parent", doneCached]]),
      "conv_parent",
    );
    expect(doneLayout.nodes.find((node) => node.id === "c_flow")?.data).toMatchObject({
      activity: "done",
      preview: summary,
    });
    expect(doneLayout.edges.find((edge) => edge.target === "c_flow")?.animated).toBe(false);

    writeOpenSubagentsInPanel(true);
    fireEvent.click(finishedRow);
    expect(opener).toHaveBeenCalledWith("c_flow");
    expect(screen.getByTestId("current-location")).toHaveTextContent(
      "/c/conv_parent?file=app.ts&diff=1&message=m1&debug=1",
    );

    writeOpenSubagentsInPanel(false);
    fireEvent.click(finishedRow);
    expect(screen.getByTestId("current-location")).toHaveTextContent("/c/c_flow?debug=1");
  });

  it("ignores late stale wait SSE, partial pre-start deltas, stale GETs, and late activity during running", async () => {
    const client = createClient();
    let listFetches = 0;
    let listMode: "initial" | "error" | "stale" = "initial";
    const activityCalls: string[] = [];

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        listFetches += 1;
        if (listMode === "error") {
          return jsonResponse({}, 500);
        }
        if (listMode === "stale") {
          return jsonResponse({
            object: "list",
            data: [
              wireChild("c_run", {
                busy: false,
                current_task_status: null,
                created_at: 130,
                display_activity: {
                  state: "queued",
                  queue_reason: "pool_full",
                  observed_at_ms: 1000,
                },
              }),
              wireChild("c_run_test", {
                busy: false,
                current_task_status: null,
                created_at: 120,
                display_activity: {
                  state: "queued",
                  queue_reason: "pool_full",
                  observed_at_ms: 1000,
                },
              }),
            ],
            has_more: false,
          });
        }
        return jsonResponse({
          object: "list",
          data: [
            wireChild("c_run", {
              busy: true,
              current_task_status: "in_progress",
              created_at: 130,
              display_activity: { state: "working", observed_at_ms: 4000 },
            }),
            wireChild("c_run_test", {
              busy: true,
              current_task_status: "in_progress",
              created_at: 120,
              display_activity: { state: "working", test: "running", observed_at_ms: 4000 },
            }),
          ],
          has_more: false,
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        activityCalls.push(url);
        return jsonResponse({
          c_run: { state: "queued", queue_reason: "pool_full", observed_at_ms: 1000 },
          c_run_test: { state: "queued", queue_reason: "pool_full", observed_at_ms: 1000 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderLifecycleSurface(client);
    await waitFor(() => {
      expect(listFetches).toBe(1);
      expect(activityCalls).toHaveLength(1);
      expect(client.isFetching()).toBe(0);
    });
    expectRowState(container, "c_run", {
      activity: "working",
      label: "Working",
      reasonContains: "Active work",
      spins: true,
      dimmed: false,
      canStop: true,
    });
    expectRowState(container, "c_run_test", {
      activity: "working",
      label: "Working",
      reasonContains: "Tests running",
      spins: true,
      dimmed: false,
      canStop: true,
    });

    // Any unsolicited refetch must fail with 500 so spurious invalidations are caught immediately.
    listMode = "error";
    for (const staleActivity of [
      { state: "queued", queue_reason: "pool_full", observed_at_ms: 1000 },
      { state: "queued", queue_reason: "releasing", observed_at_ms: 2000 },
      { state: "test-queued", test: "queued", ahead: 2, observed_at_ms: 2500 },
      { state: "waiting", background: true, observed_at_ms: 3000 },
    ]) {
      emitWireEvent("session.child_session.updated", {
        type: "session.child_session.updated",
        conversation_id: "conv_parent",
        child_session_id: "c_run",
        child: { id: "c_run", busy: false, display_activity: staleActivity },
      });
    }
    for (const staleStatus of ["launching", "queued", "launch_unconfirmed", "waiting"]) {
      emitWireEvent("session.child_session.updated", {
        type: "session.child_session.updated",
        conversation_id: "conv_parent",
        child_session_id: "c_run",
        child: { id: "c_run", busy: false, current_task_status: staleStatus },
      });
    }

    await waitFor(() => {
      expect(client.isFetching()).toBe(0);
    });
    expect(listFetches).toBe(1);
    const cachedAfterStale = client
      .getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"))
      ?.find((row) => row.id === "c_run");
    expect(cachedAfterStale?.busy).toBe(true);
    expect(cachedAfterStale?.display_activity).toEqual({ state: "working", observed_at_ms: 4000 });
    expect(cachedAfterStale?.activityClearedAt).toBeUndefined();
    expectRowState(container, "c_run", {
      activity: "working",
      label: "Working",
      reasonContains: "Active work",
      spins: true,
      dimmed: false,
      canStop: true,
    });

    // Stale 200 GET and late /child_activity receipts also cannot regress working.
    listMode = "stale";
    await act(async () => {
      await client.refetchQueries({ queryKey: childSessionsQueryKey("conv_parent") });
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    await waitFor(() => {
      expect(listFetches).toBe(2);
      expect(activityCalls).toHaveLength(2);
    });
    expectRowState(container, "c_run", {
      activity: "working",
      label: "Working",
      reasonContains: "Active work",
      spins: true,
      dimmed: false,
      canStop: true,
    });
    expectRowState(container, "c_run_test", {
      activity: "working",
      label: "Working",
      reasonContains: "Tests running",
      spins: true,
      dimmed: false,
      canStop: true,
    });
  });

  it("preserves finished state and preview under stale wait notices while letting newer work supersede done", async () => {
    const client = createClient();
    const preview = "Final summary ready for handback.";
    let listFetches = 0;
    let listMode: "initial" | "error" = "initial";

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        listFetches += 1;
        if (listMode === "error") return jsonResponse({}, 500);
        return jsonResponse({
          object: "list",
          data: [
            wireChild("c_done", {
              busy: false,
              current_task_status: "completed",
              last_message_preview: preview,
              created_at: 110,
              display_activity: { state: "done", observed_at_ms: 5000 },
            }),
          ],
          has_more: false,
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        return jsonResponse({
          c_done: { state: "queued", queue_reason: "pool_full", observed_at_ms: 1000 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderLifecycleSurface(client);
    await waitFor(() => {
      expect(listFetches).toBe(1);
      expect(client.isFetching()).toBe(0);
    });
    listMode = "error";

    for (const stalePayload of [
      {
        id: "c_done",
        busy: false,
        last_message_preview: null,
        display_activity: { state: "queued", queue_reason: "pool_full", observed_at_ms: 1000 },
      },
      {
        id: "c_done",
        busy: false,
        display_activity: { state: "queued", queue_reason: "releasing", observed_at_ms: 2000 },
      },
      {
        id: "c_done",
        busy: false,
        last_message_preview: null,
        display_activity: { state: "unverified", observed_at_ms: 3000 },
      },
      {
        id: "c_done",
        busy: false,
        display_activity: { state: "test-queued", test: "queued", ahead: 1, observed_at_ms: 4000 },
      },
      {
        id: "c_done",
        busy: false,
        current_task_status: "launching",
        last_message_preview: null,
      },
      {
        id: "c_done",
        busy: false,
        current_task_status: "queued",
      },
      {
        id: "c_done",
        busy: false,
        current_task_status: "launch_unconfirmed",
        last_message_preview: null,
      },
      {
        id: "c_done",
        busy: false,
        current_task_status: "waiting",
      },
    ]) {
      emitWireEvent("session.child_session.updated", {
        type: "session.child_session.updated",
        conversation_id: "conv_parent",
        child_session_id: "c_done",
        child: stalePayload,
      });
    }

    await act(async () => {
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    await waitFor(() => {
      expect(client.isFetching()).toBe(0);
    });
    expect(listFetches).toBe(1);

    const row = expectRowState(container, "c_done", {
      activity: "done",
      label: "Done",
      reasonContains: "Turn delivered",
      spins: false,
      dimmed: true,
      canStop: false,
    });
    expect(
      client
        .getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"))
        ?.find((item) => item.id === "c_done")?.display_activity,
    ).toEqual({ state: "done", observed_at_ms: 5000 });
    fireEvent.focus(row);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(preview);

    const cached =
      client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent")) ?? [];
    const layout = buildGraphLayout(
      "conv_parent",
      "main",
      "idle",
      "Idle",
      null,
      new Map([["conv_parent", cached]]),
      "conv_parent",
    );
    expect(layout.nodes.find((node) => node.id === "c_done")?.data).toMatchObject({
      activity: "done",
      preview,
    });

    // Newer server-timestamped wait supersedes done when the child is reused.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_done",
      child: {
        id: "c_done",
        busy: false,
        last_message_preview: preview,
        display_activity: { state: "queued", queue_reason: "pool_full", observed_at_ms: 6000 },
      },
    });
    await waitFor(() => {
      expectRowState(container, "c_done", {
        activity: "queued",
        label: "Queued",
        reasonContains: "Waiting for an available slot",
        spins: false,
        dimmed: false,
      });
    });

    // Returning to done, then receiving a real Turn 2 busy start clears stale done to unverified.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_done",
      child: {
        id: "c_done",
        busy: false,
        current_task_status: "completed",
        last_message_preview: preview,
        display_activity: { state: "done", observed_at_ms: 7000 },
      },
    });
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_done",
      child: {
        id: "c_done",
        busy: true,
        current_task_status: "in_progress",
      },
    });
    await waitFor(() => {
      expectRowState(container, "c_done", {
        activity: "unverified",
        label: "Unverified",
        reasonContains: "Insufficient evidence",
        spins: false,
        dimmed: false,
        canStop: true,
      });
    });
  });

  it("never invents failure or completion for partial launch_unconfirmed/completed rows and allows pre-start queued -> launching", async () => {
    const client = createClient();
    const opener = vi.fn(() => true);

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        return jsonResponse({
          object: "list",
          data: [
            wireChild("c_unconfirmed", {
              busy: false,
              current_task_status: "launch_unconfirmed",
              created_at: 130,
            }),
            wireChild("c_partial_done", {
              busy: false,
              current_task_status: "completed",
              last_message_preview: "Draft output",
              created_at: 120,
            }),
            wireChild("c_prestart", {
              busy: false,
              current_task_status: null,
              created_at: 110,
              display_activity: {
                state: "queued",
                queue_reason: "pool_full",
                observed_at_ms: 1000,
              },
            }),
          ],
          has_more: false,
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        return jsonResponse({
          c_prestart: { state: "queued", queue_reason: "pool_full", observed_at_ms: 1000 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderLifecycleSurface(client, { opener });
    const draftRow = await waitFor(() => {
      expectRowState(container, "c_unconfirmed", {
        activity: "unverified",
        label: "Unverified",
        reasonContains: "Insufficient evidence",
        spins: false,
        dimmed: false,
        canStop: false,
      });
      return expectRowState(container, "c_partial_done", {
        activity: "unverified",
        label: "Unverified",
        reasonContains: "Insufficient evidence",
        spins: false,
        dimmed: false,
        canStop: false,
      });
    });
    expect(screen.queryByTestId("subagent-task-pill")).toBeNull();
    fireEvent.focus(draftRow);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Draft output");
    writeOpenSubagentsInPanel(true);
    fireEvent.click(draftRow);
    expect(opener).toHaveBeenCalledWith("c_partial_done");

    // Pre-start queued row may still transition to partial launching.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_prestart",
      child: {
        id: "c_prestart",
        busy: false,
        current_task_status: "launching",
        last_message_preview: null,
      },
    });
    await waitFor(() => {
      expectRowState(container, "c_prestart", {
        activity: "launching",
        label: "Launching",
        reasonContains: "Starting up",
        spins: false,
        dimmed: false,
        canStop: true,
      });
    });
  });

  it("keeps bilingual en/zh-CN copy, neutral unverified tone, and no duplicate status labels across lifecycle states", () => {
    const cases: {
      child: ChildSessionInfo;
      en: { label: string; details: string };
      zh: { label: string; details: string };
    }[] = [
      {
        child: cachedInfo("c_pool", {
          display_activity: { state: "queued", queue_reason: "pool_full", observed_at_ms: 1 },
        }),
        en: { label: "Queued", details: "Waiting for an available slot" },
        zh: { label: "排队中", details: "等待可用槽位" },
      },
      {
        child: cachedInfo("c_rel", {
          display_activity: { state: "queued", queue_reason: "releasing", observed_at_ms: 2 },
        }),
        en: { label: "Queued", details: "Starting from queue" },
        zh: { label: "排队中", details: "正在出队启动" },
      },
      {
        child: cachedInfo("c_unconf", { current_task_status: "launch_unconfirmed" }),
        en: { label: "Unverified", details: "Insufficient evidence" },
        zh: { label: "状态待确认", details: "证据不足" },
      },
      {
        child: cachedInfo("c_work", {
          busy: true,
          current_task_status: "in_progress",
          display_activity: { state: "working", observed_at_ms: 3 },
        }),
        en: { label: "Working", details: "Active work" },
        zh: { label: "执行中", details: "正在处理当前任务" },
      },
      {
        child: cachedInfo("c_fin", {
          current_task_status: "completed",
          display_activity: { state: "done", observed_at_ms: 4 },
        }),
        en: { label: "Done", details: "Turn delivered" },
        zh: { label: "已完成", details: "本轮已交付" },
      },
    ];

    for (const item of cases) {
      const en = childStatus(item.child, "en");
      const zh = childStatus(item.child, "zh-CN");
      expect(en.label).toBe(item.en.label);
      expect(en.details).toBe(item.en.details);
      expect(zh.label).toBe(item.zh.label);
      expect(zh.details).toBe(item.zh.details);
      expect(en.details).not.toBe(en.label);
      expect(zh.details).not.toBe(zh.label);
    }

    expect(childStatusText("unverified", "en").details).toBe("Insufficient evidence");
    expect(childStatusText("unverified", "zh-CN").details).toBe("证据不足");
    expect(childStatusTone("unverified")).toBe(childStatusTone("waiting"));
    expect(childStatusTone("unverified")).not.toBe(childStatusTone("failed"));
  });

  it("resumes /child_activity polling after releasing -> unverified -> elicitation 0 -> 1 -> 0", async () => {
    const client = createClient();
    const activityCalls: string[] = [];
    let activityRound = 0;

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        return jsonResponse({
          object: "list",
          data: [
            wireChild("c_elicit", {
              display_activity: {
                state: "queued",
                queue_reason: "releasing",
                observed_at_ms: 1000,
              },
            }),
          ],
          has_more: false,
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        activityCalls.push(url);
        activityRound += 1;
        if (activityRound === 1) {
          return jsonResponse({
            c_elicit: { state: "queued", queue_reason: "releasing", observed_at_ms: 1100 },
          });
        }
        return jsonResponse({
          c_elicit: { state: "working", observed_at_ms: 3000 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderLifecycleSurface(client);
    await waitFor(() => {
      expect(activityCalls).toHaveLength(1);
      expect(client.isFetching()).toBe(0);
    });

    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_elicit",
      child: { id: "c_elicit", display_activity: { state: "unverified", observed_at_ms: 2000 } },
    });
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_elicit",
      child: { id: "c_elicit", pending_elicitations_count: 1 },
    });
    await waitFor(() => {
      expectRowState(container, "c_elicit", {
        activity: "awaiting",
        label: "Needs response",
        reasonContains: "Waiting for your reply",
        spins: false,
        dimmed: false,
      });
    });
    expect(
      client
        .getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"))
        ?.find((row) => row.id === "c_elicit")?.activityRefreshPending,
    ).toBe(true);

    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_elicit",
      child: { id: "c_elicit", pending_elicitations_count: 0 },
    });
    await waitFor(() => {
      const cached = client
        .getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"))
        ?.find((row) => row.id === "c_elicit");
      expect(cached?.display_activity).toEqual({ state: "unverified", observed_at_ms: 2000 });
      expect(cached?.activityClearedAt).toBeUndefined();
      expect(cached?.activityRefreshPending).toBe(true);
      expectRowState(container, "c_elicit", {
        activity: "unverified",
        label: "Unverified",
        reasonContains: "Insufficient evidence",
        spins: false,
        dimmed: false,
      });
    });

    await act(async () => {
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    await waitFor(() => {
      expect(activityCalls).toHaveLength(2);
      expect(activityCalls[1]).toBe("/v1/sessions/conv_parent/child_activity?child_id=c_elicit");
      expectRowState(container, "c_elicit", {
        activity: "working",
        label: "Working",
        reasonContains: "Active work",
        spins: true,
        dimmed: false,
      });
    });
  });
});

describe("child-session SSE cache invariants (review findings)", () => {
  const key = childSessionsQueryKey("conv_parent");

  it.each<[string, Record<string, unknown>]>([
    [
      "stale pool_full",
      {
        busy: false,
        display_activity: { state: "queued", queue_reason: "pool_full", observed_at_ms: 1000 },
      },
    ],
    [
      "stale releasing",
      {
        busy: false,
        display_activity: { state: "queued", queue_reason: "releasing", observed_at_ms: 2000 },
      },
    ],
    [
      "stale test-queued",
      {
        busy: false,
        display_activity: { state: "test-queued", test: "queued", ahead: 2, observed_at_ms: 2500 },
      },
    ],
    [
      "stale waiting/background",
      {
        busy: false,
        display_activity: { state: "waiting", background: true, observed_at_ms: 3000 },
      },
    ],
    [
      "stale unverified",
      {
        busy: false,
        display_activity: { state: "unverified", observed_at_ms: 3500 },
      },
    ],
    ["stale partial launching", { busy: false, current_task_status: "launching" }],
    ["stale partial queued", { busy: false, current_task_status: "queued" }],
    [
      "stale partial launch_unconfirmed",
      { busy: false, current_task_status: "launch_unconfirmed" },
    ],
    ["stale partial waiting", { busy: false, current_task_status: "waiting" }],
  ])("suppresses %s without mutating working or done cache rows or refetching", (_name, delta) => {
    const client = createClient();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    for (const [id, baseline] of [
      [
        "c_work",
        cachedInfo("c_work", {
          busy: true,
          current_task_status: "in_progress",
          display_activity: { state: "working", observed_at_ms: 4000 },
        }),
      ],
      [
        "c_done",
        cachedInfo("c_done", {
          busy: false,
          current_task_status: "completed",
          last_message_preview: "Final summary",
          display_activity: { state: "done", observed_at_ms: 5000 },
        }),
      ],
    ] as const) {
      client.setQueryData<ChildSessionInfo[]>(key, [baseline]);
      emitWireEvent("session.child_session.updated", {
        type: "session.child_session.updated",
        conversation_id: "conv_parent",
        child_session_id: id,
        child: { id, ...delta },
      });
      const after = client.getQueryData<ChildSessionInfo[]>(key)?.[0];
      expect(after).toEqual(baseline);
      expect(invalidateSpy).not.toHaveBeenCalled();
    }
  });

  it("still refreshes missing preview for a Claude-native completion carrying a stale done observation", () => {
    const client = createClient();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const working = cachedInfo("c_native", {
      busy: true,
      current_task_status: "in_progress",
      display_activity: { state: "working", observed_at_ms: 4000 },
    });
    client.setQueryData<ChildSessionInfo[]>(key, [working]);

    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_native",
      child: {
        id: "c_native",
        busy: false,
        display_activity: { state: "done", observed_at_ms: 1000 },
      },
    });

    expect(client.getQueryData<ChildSessionInfo[]>(key)?.[0]).toEqual(working);
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: key });
  });

  it("preserves recovery eligibility across elicitation deltas, clears on quarantine, and denies bare unverified", () => {
    const client = createClient();

    // releasing -> unverified acquires recovery eligibility.
    client.setQueryData<ChildSessionInfo[]>(key, [
      cachedInfo("c_rec", {
        display_activity: { state: "queued", queue_reason: "releasing", observed_at_ms: 1000 },
      }),
    ]);
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: { id: "c_rec", display_activity: { state: "unverified", observed_at_ms: 2000 } },
    });
    expect(client.getQueryData<ChildSessionInfo[]>(key)?.[0]?.activityRefreshPending).toBe(true);

    // Clearing pending_elicitations_count keeps unverified + recovery eligibility intact.
    const rowWithCount = client.getQueryData<ChildSessionInfo[]>(key)![0];
    client.setQueryData<ChildSessionInfo[]>(key, [
      { ...rowWithCount, pending_elicitations_count: 1 },
    ]);
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: { id: "c_rec", pending_elicitations_count: 0 },
    });
    expect(client.getQueryData<ChildSessionInfo[]>(key)?.[0]).toMatchObject({
      pending_elicitations_count: 0,
      display_activity: { state: "unverified", observed_at_ms: 2000 },
      activityRefreshPending: true,
    });

    // Raising pending_elicitations_count clears display_activity for awaiting while keeping recovery eligibility.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: { id: "c_rec", pending_elicitations_count: 1 },
    });
    expect(client.getQueryData<ChildSessionInfo[]>(key)?.[0]).toMatchObject({
      pending_elicitations_count: 1,
      display_activity: null,
      activityRefreshPending: true,
    });

    // Quarantine entry clears recovery eligibility; exiting to bare unverified must not re-acquire it.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: { id: "c_rec", activity_unverified: true },
    });
    expect(
      client.getQueryData<ChildSessionInfo[]>(key)?.[0]?.activityRefreshPending,
    ).toBeUndefined();
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: {
        id: "c_rec",
        activity_unverified: false,
        display_activity: { state: "unverified", observed_at_ms: 3000 },
      },
    });
    expect(
      client.getQueryData<ChildSessionInfo[]>(key)?.[0]?.activityRefreshPending,
    ).toBeUndefined();

    // A second bare unverified observation with no prior eligibility stays non-refreshable.
    client.setQueryData<ChildSessionInfo[]>(key, [
      cachedInfo("c_bare", {
        display_activity: { state: "unverified", observed_at_ms: 1000 },
      }),
    ]);
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_bare",
      child: { id: "c_bare", display_activity: { state: "unverified", observed_at_ms: 2000 } },
    });
    expect(
      client.getQueryData<ChildSessionInfo[]>(key)?.[0]?.activityRefreshPending,
    ).toBeUndefined();
  });

  it("allows queued -> launching when an earlier turn left busy=true on the cached row", () => {
    const client = createClient();
    client.setQueryData<ChildSessionInfo[]>(key, [
      cachedInfo("c_reuse", {
        busy: true,
        current_task_status: "in_progress",
        display_activity: { state: "working", observed_at_ms: 1000 },
      }),
    ]);

    // Timestamped queued update omits busy, retaining busy=true from Turn 1.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_reuse",
      child: {
        id: "c_reuse",
        display_activity: { state: "queued", queue_reason: "pool_full", observed_at_ms: 2000 },
      },
    });
    expect(client.getQueryData<ChildSessionInfo[]>(key)?.[0]).toMatchObject({
      busy: true,
      display_activity: { state: "queued", queue_reason: "pool_full", observed_at_ms: 2000 },
    });

    // Explicit pre-start display_activity beats retained busy=true so launching is accepted.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_reuse",
      child: {
        id: "c_reuse",
        busy: false,
        current_task_status: "launching",
        last_message_preview: null,
      },
    });
    expect(client.getQueryData<ChildSessionInfo[]>(key)?.[0]).toMatchObject({
      busy: false,
      current_task_status: "launching",
      display_activity: null,
    });
  });

  it("clears recovery eligibility on partial completion when display_activity is already null", () => {
    const client = createClient();
    client.setQueryData<ChildSessionInfo[]>(key, [
      cachedInfo("c_rec", {
        display_activity: { state: "queued", queue_reason: "releasing", observed_at_ms: 1000 },
      }),
    ]);
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: { id: "c_rec", display_activity: { state: "unverified", observed_at_ms: 2000 } },
    });
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: { id: "c_rec", pending_elicitations_count: 1 },
    });
    expect(client.getQueryData<ChildSessionInfo[]>(key)?.[0]).toMatchObject({
      display_activity: null,
      activityRefreshPending: true,
    });

    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: { id: "c_rec", busy: false, current_task_status: "completed" },
    });
    expect(
      client.getQueryData<ChildSessionInfo[]>(key)?.[0]?.activityRefreshPending,
    ).toBeUndefined();

    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_rec",
      child: { id: "c_rec", display_activity: { state: "unverified", observed_at_ms: 4000 } },
    });
    expect(
      client.getQueryData<ChildSessionInfo[]>(key)?.[0]?.activityRefreshPending,
    ).toBeUndefined();
  });

  it("keeps the busy guard when working -> unverified retains busy=true and a late launching arrives", () => {
    const client = createClient();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    client.setQueryData<ChildSessionInfo[]>(key, [
      cachedInfo("c_ambig", {
        busy: true,
        current_task_status: "in_progress",
        display_activity: { state: "working", observed_at_ms: 1000 },
      }),
    ]);

    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_ambig",
      child: { id: "c_ambig", display_activity: { state: "unverified", observed_at_ms: 2000 } },
    });
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_ambig",
      child: { id: "c_ambig", busy: false, current_task_status: "launching" },
    });

    expect(client.getQueryData<ChildSessionInfo[]>(key)?.[0]).toMatchObject({
      busy: true,
      current_task_status: "in_progress",
      display_activity: { state: "unverified", observed_at_ms: 2000 },
    });
    expect(invalidateSpy).not.toHaveBeenCalled();
  });
});
