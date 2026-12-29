import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as UseAgentCostsModule from "@/hooks/useAgentCosts";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  childSessionsQueryKey,
  type ChildSessionInfo,
  type ChildSessionWire,
} from "@/hooks/useChildSessions";
import { authenticatedFetch } from "@/lib/identity";
import { parseEvent } from "@/lib/sse";
import { handleSessionEvent, initChatStore, useChatStore } from "@/store/chatStore";
import { buildGraphLayout } from "./subagentGraphLayout";
import { SubagentsPanel } from "./SubagentsPanel";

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

function wireChild(id: string, overrides: Partial<ChildSessionWire> = {}): ChildSessionWire {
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
    ...overrides,
  };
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
  initChatStore(client);
  return client;
}

function renderPanel(client: QueryClient, rootSessionId = "conv_parent") {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/c/${rootSessionId}`]}>
        <TooltipProvider delayDuration={0}>
          <SubagentsPanel conversationId={rootSessionId} rootSessionId={rootSessionId} />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  fetchMock.mockReset();
  useChatStore.setState({ conversationId: "conv_parent", redirectToConversationId: null });
});

afterEach(() => {
  cleanup();
  useChatStore.setState({ conversationId: null, redirectToConversationId: null });
});

describe("SubagentsPanel real-entry acceptance (combined tree)", () => {
  it("S1: renders running vs waiting vs completed vs legacy completed and batches child_activity", async () => {
    const client = createClient();
    const activityCalls: string[] = [];
    let activityRound = 0;

    const initialRows: ChildSessionWire[] = [
      wireChild("c_work", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 180,
        display_activity: { state: "working", observed_at_ms: 1000 },
      }),
      wireChild("c_test_q", {
        busy: false,
        current_task_status: "completed",
        created_at: 170,
        display_activity: { state: "test-queued", test: "queued", ahead: 2, observed_at_ms: 1000 },
      }),
      wireChild("c_testing", {
        busy: false,
        current_task_status: "completed",
        created_at: 160,
        display_activity: { state: "testing", test: "running", observed_at_ms: 1000 },
      }),
      wireChild("c_parent", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 150,
        display_activity: { state: "parent", reply_wait: true, observed_at_ms: 1000 },
      }),
      wireChild("c_peer", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 140,
        display_activity: {
          state: "peer",
          reply_wait: true,
          target: "Review sibling",
          observed_at_ms: 1000,
        },
      }),
      wireChild("c_await", {
        busy: true,
        pending_elicitations_count: 1,
        created_at: 130,
        display_activity: { state: "awaiting", observed_at_ms: 1000 },
      }),
      wireChild("c_done", {
        busy: false,
        current_task_status: "completed",
        created_at: 120,
        display_activity: { state: "done", observed_at_ms: 1000 },
      }),
      wireChild("c_legacy", {
        busy: false,
        current_task_status: "completed",
        created_at: 110,
      }),
    ];

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        return jsonResponse({ object: "list", data: initialRows, has_more: false });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        activityCalls.push(url);
        activityRound += 1;
        if (activityRound === 1) {
          return jsonResponse({
            c_test_q: { state: "testing", test: "running", observed_at_ms: 2000 },
            c_testing: { state: "testing", test: "running", observed_at_ms: 2000 },
            c_parent: { state: "parent", reply_wait: true, observed_at_ms: 2000 },
            c_peer: {
              state: "peer",
              reply_wait: true,
              target: "Review sibling",
              observed_at_ms: 2000,
            },
            c_done: { state: "done", observed_at_ms: 2000 },
          });
        }
        return jsonResponse({
          c_test_q: { state: "pending", observed_at_ms: 3000 },
          c_testing: { state: "pending", observed_at_ms: 3000 },
          c_parent: { state: "parent", reply_wait: true, observed_at_ms: 3000 },
          c_peer: {
            state: "peer",
            reply_wait: true,
            target: "Review sibling",
            observed_at_ms: 3000,
          },
          c_done: { state: "done", observed_at_ms: 3000 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderPanel(client);

    await waitFor(() => expect(activityCalls).toHaveLength(1));
    expect(activityCalls[0]).toBe(
      "/v1/sessions/conv_parent/child_activity?child_id=c_test_q&child_id=c_testing&child_id=c_parent&child_id=c_peer&child_id=c_done",
    );

    // After round 1: c_test_q progressed to testing; only c_work spins; only c_done dims.
    await waitFor(() =>
      expect(
        within(childRows(container, "c_test_q")[0]).getByTestId("subagent-status-avatar"),
      ).toHaveAttribute("data-activity", "testing"),
    );

    expectRowState(container, "c_work", {
      activity: "working",
      label: "Working",
      iconClass: "lucide-loader-circle",
      spins: true,
      dimmed: false,
      canStop: true,
    });
    expectRowState(container, "c_test_q", {
      activity: "testing",
      label: "Testing",
      iconClass: "lucide-flask-conical",
      spins: false,
      dimmed: false,
      canStop: false,
    });
    expectRowState(container, "c_testing", {
      activity: "testing",
      label: "Testing",
      iconClass: "lucide-flask-conical",
      spins: false,
      dimmed: false,
      canStop: false,
    });
    expectRowState(container, "c_parent", {
      activity: "parent",
      label: "Parent reply",
      reasonContains: "Waiting for parent",
      iconClass: "lucide-arrow-up-to-line",
      spins: false,
      dimmed: false,
      canStop: true,
    });
    expectRowState(container, "c_peer", {
      activity: "peer",
      label: "Peer reply",
      reasonContains: "Review sibling",
      iconClass: "lucide-messages-square",
      spins: false,
      dimmed: false,
      canStop: true,
    });
    expectRowState(container, "c_await", {
      activity: "awaiting",
      label: "Needs response",
      iconClass: "lucide-circle-question-mark",
      spins: false,
      dimmed: false,
      canStop: true,
    });
    expectRowState(container, "c_done", {
      activity: "done",
      label: "Done",
      iconClass: "lucide-check",
      spins: false,
      dimmed: true,
      canStop: false,
    });
    expectRowState(container, "c_legacy", {
      activity: "unverified",
      label: "Unverified",
      iconClass: "lucide-circle-question-mark",
      spins: false,
      dimmed: false,
      canStop: false,
    });

    // Round 2: completed wait becomes pending (not done, not dimmed).
    await act(async () => {
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    await waitFor(() =>
      expect(
        within(childRows(container, "c_testing")[0]).getByTestId("subagent-status-avatar"),
      ).toHaveAttribute("data-activity", "pending"),
    );
    expectRowState(container, "c_test_q", {
      activity: "pending",
      label: "Reply pending",
      iconClass: "lucide-messages-square",
      spins: false,
      dimmed: false,
    });
    expectRowState(container, "c_testing", {
      activity: "pending",
      label: "Reply pending",
      iconClass: "lucide-messages-square",
      spins: false,
      dimmed: false,
    });
  });

  it("S2: same turn-end/journal/sibling events never leave active children shown ended", async () => {
    const client = createClient();
    let listFetches = 0;
    let serverRows: ChildSessionWire[] = [
      wireChild("c_active", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 130,
        display_activity: { state: "working", observed_at_ms: 2000 },
      }),
      wireChild("c_waiter", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 120,
        display_activity: { state: "working", observed_at_ms: 2000 },
      }),
      wireChild("c_other", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 110,
        display_activity: { state: "working", observed_at_ms: 2000 },
      }),
    ];
    const listGate: { promise: Promise<void> | null } = { promise: null };
    const armListGate = (): (() => void) => {
      let release: () => void = () => {};
      listGate.promise = new Promise<void>((resolve) => {
        release = resolve;
      });
      return release;
    };

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        listFetches += 1;
        if (listGate.promise) {
          const pending = listGate.promise;
          listGate.promise = null;
          await pending;
        }
        return jsonResponse({
          object: "list",
          data: serverRows,
          has_more: false,
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        return jsonResponse(
          Object.fromEntries(
            serverRows
              .filter(
                (row) =>
                  row.display_activity !== undefined &&
                  row.display_activity !== null &&
                  typeof row.display_activity === "object" &&
                  ((row.display_activity as Record<string, unknown>).test ||
                    (row.display_activity as Record<string, unknown>).reply_wait ||
                    (row.display_activity as Record<string, unknown>).queue_reason ||
                    (row.display_activity as Record<string, unknown>).background ||
                    ["queued", "waiting", "done"].includes(
                      String((row.display_activity as Record<string, unknown>).state),
                    )),
              )
              .map((row) => [row.id, row.display_activity]),
          ),
        );
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderPanel(client);
    await waitFor(() => {
      expectRowState(container, "c_waiter", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
    });

    // Full wait fanout on declaring-turn idle stays test-queued, not ended.
    serverRows = serverRows.map((row) =>
      row.id === "c_waiter"
        ? {
            ...row,
            busy: false,
            current_task_status: "completed",
            last_message_preview: null,
            display_activity: {
              state: "test-queued",
              test: "queued",
              ahead: 1,
              observed_at_ms: 2100,
            },
          }
        : row,
    );
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_waiter",
      child: {
        id: "c_waiter",
        busy: false,
        current_task_status: "completed",
        last_message_preview: null,
        display_activity: {
          state: "test-queued",
          test: "queued",
          ahead: 1,
          observed_at_ms: 2100,
        },
      },
    });
    expect(
      client
        .getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"))
        ?.find((row) => row.id === "c_waiter")?.display_activity,
    ).toEqual({
      state: "test-queued",
      test: "queued",
      ahead: 1,
      observed_at_ms: 2100,
    });
    // Immediate repeated partial runner delta omits display_activity and must preserve test-queued.
    const fetchesBeforeWaiterPartial = listFetches;
    const releaseWaiterList = armListGate();
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_waiter",
      child: {
        id: "c_waiter",
        busy: false,
        current_task_status: "completed",
      },
    });
    expect(
      client
        .getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"))
        ?.find((row) => row.id === "c_waiter")?.display_activity,
    ).toEqual({
      state: "test-queued",
      test: "queued",
      ahead: 1,
      observed_at_ms: 2100,
    });
    await waitFor(() => {
      expectRowState(container, "c_waiter", {
        activity: "test-queued",
        label: "Tests queued",
        reasonContains: "#1",
        iconClass: "lucide-hourglass",
        spins: false,
        dimmed: false,
      });
      expectRowState(container, "c_active", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
      expect(listFetches).toBeGreaterThan(fetchesBeforeWaiterPartial);
    });
    releaseWaiterList();
    await waitFor(() =>
      expect(client.isFetching({ queryKey: childSessionsQueryKey("conv_parent") })).toBe(0),
    );

    // Sibling completion + journal work_state event on the same parent stream must leave c_active working.
    serverRows = serverRows.map((row) =>
      row.id === "c_other"
        ? {
            ...row,
            busy: false,
            current_task_status: "completed",
            last_message_preview: "done",
            display_activity: { state: "done", observed_at_ms: 2200 },
          }
        : row,
    );
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_other",
      child: {
        id: "c_other",
        busy: false,
        current_task_status: "completed",
        last_message_preview: "done",
        display_activity: { state: "done", observed_at_ms: 2200 },
      },
    });
    emitWireEvent("session.journal.appended", {
      type: "session.journal.appended",
      conversation_id: "conv_parent",
      entry: { id: "j_1", position: 1, kind: "status", step: "s1", content: { status: "done" } },
      work_state: {
        version: 1,
        code: "result",
        owner: "c_other",
        next_action: "Collect result.",
        stale: false,
        revision: "0123456789abcdef",
        parts: [],
      },
    });
    await waitFor(() => {
      expectRowState(container, "c_other", {
        activity: "done",
        label: "Done",
        spins: false,
        dimmed: true,
      });
      expectRowState(container, "c_active", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
      expectRowState(container, "c_waiter", {
        activity: "test-queued",
        label: "Tests queued",
        reasonContains: "#1",
        spins: false,
        dimmed: false,
      });
    });

    // Partial idle delta on c_active drops to unverified (never done), then refetch restores test-queued.
    serverRows = serverRows.map((row) =>
      row.id === "c_active"
        ? {
            ...row,
            busy: false,
            current_task_status: "completed",
            display_activity: {
              state: "test-queued",
              test: "queued",
              ahead: 2,
              observed_at_ms: 2500,
            },
          }
        : row,
    );
    const fetchesBeforeActiveDelta = listFetches;
    const releaseActiveList = armListGate();
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_active",
      child: {
        id: "c_active",
        busy: false,
        current_task_status: "completed",
      },
    });
    await waitFor(() => {
      expectRowState(container, "c_active", {
        activity: "unverified",
        label: "Unverified",
        spins: false,
        dimmed: false,
      });
      expect(listFetches).toBeGreaterThan(fetchesBeforeActiveDelta);
    });
    releaseActiveList();
    await waitFor(() => {
      expectRowState(container, "c_active", {
        activity: "test-queued",
        label: "Tests queued",
        reasonContains: "#2",
        spins: false,
        dimmed: false,
      });
    });
  });

  it("S3: rejects late SSE, child_activity, and stale GET receipts and blocks resurrection", async () => {
    const client = createClient();
    let listFetches = 0;
    let activityFetches = 0;

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        listFetches += 1;
        if (listFetches === 1) {
          return jsonResponse({
            object: "list",
            data: [
              wireChild("c_work", {
                busy: true,
                current_task_status: "in_progress",
                created_at: 130,
                display_activity: { state: "working", observed_at_ms: 3000 },
              }),
              wireChild("c_wait", {
                busy: false,
                current_task_status: "completed",
                created_at: 120,
                display_activity: { state: "testing", test: "running", observed_at_ms: 2500 },
              }),
              wireChild("c_done", {
                busy: false,
                current_task_status: "completed",
                created_at: 110,
                display_activity: { state: "done", observed_at_ms: 1000 },
              }),
            ],
            has_more: false,
          });
        }
        return jsonResponse({
          object: "list",
          data: [
            wireChild("c_work", {
              busy: false,
              current_task_status: "completed",
              created_at: 130,
              display_activity: { state: "done", observed_at_ms: 2500 },
            }),
            wireChild("c_wait", {
              busy: false,
              current_task_status: "completed",
              created_at: 120,
              display_activity: { state: "testing", test: "running", observed_at_ms: 2500 },
            }),
            wireChild("c_done", {
              busy: false,
              current_task_status: "completed",
              created_at: 110,
              display_activity: { state: "done", observed_at_ms: 1000 },
            }),
          ],
          has_more: false,
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        activityFetches += 1;
        return jsonResponse({
          c_wait: { state: "done", observed_at_ms: 1500 },
          c_done: { state: "done", observed_at_ms: 1000 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderPanel(client);
    await waitFor(() => expect(childRows(container, "c_work")).toHaveLength(1));

    // Late SSE done cannot override newer working.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_work",
      child: {
        id: "c_work",
        busy: false,
        current_task_status: "completed",
        last_message_preview: "stale reply",
        display_activity: { state: "done", observed_at_ms: 2500 },
      },
    });
    await waitFor(() => {
      expectRowState(container, "c_work", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
      const cached = client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"));
      expect(cached?.find((row) => row.id === "c_work")?.display_activity?.observed_at_ms).toBe(
        3000,
      );
    });

    // Late /child_activity done (1500 < 2500) cannot override testing.
    await waitFor(() => {
      expect(activityFetches).toBeGreaterThanOrEqual(1);
      expect(client.isFetching({ queryKey: ["child_activity", "conv_parent"] })).toBe(0);
    });
    const activityFetchesBeforeRefetch = activityFetches;
    await act(async () => {
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    expect(activityFetches).toBe(activityFetchesBeforeRefetch + 1);
    await waitFor(() => {
      expectRowState(container, "c_wait", {
        activity: "testing",
        label: "Testing",
        spins: false,
        dimmed: false,
      });
      const cached = client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"));
      expect(cached?.find((row) => row.id === "c_wait")?.display_activity?.observed_at_ms).toBe(
        2500,
      );
    });

    // Stale GET /child_sessions returning done (2500 < 3000) cannot overwrite working.
    const fetchesBeforeStaleGet = listFetches;
    await act(async () => {
      await client.refetchQueries({ queryKey: childSessionsQueryKey("conv_parent") });
    });
    expect(listFetches).toBe(fetchesBeforeStaleGet + 1);
    await waitFor(() => {
      expectRowState(container, "c_work", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
    });

    // Clearing prior done (1000) via lifecycle delta blocks resurrecting done at 1000 or 900.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_done",
      child: { id: "c_done", busy: true, current_task_status: "in_progress" },
    });
    for (const staleMs of [1000, 900]) {
      emitWireEvent("session.child_session.updated", {
        type: "session.child_session.updated",
        conversation_id: "conv_parent",
        child_session_id: "c_done",
        child: {
          id: "c_done",
          busy: false,
          current_task_status: "completed",
          last_message_preview: "stale",
          display_activity: { state: "done", observed_at_ms: staleMs },
        },
      });
    }
    await waitFor(() => {
      expectRowState(container, "c_done", {
        activity: "unverified",
        label: "Unverified",
        spins: false,
        dimmed: false,
      });
    });

    // A stale GET returning done (1000) after the clear still cannot resurrect c_done.
    await act(async () => {
      await client.refetchQueries({ queryKey: childSessionsQueryKey("conv_parent") });
    });
    await waitFor(() => {
      expectRowState(container, "c_done", {
        activity: "unverified",
        label: "Unverified",
        spins: false,
        dimmed: false,
      });
    });
  });

  it("S4: handles parent rotation, archived child replacement, and same-child reuse after handback", async () => {
    const client = createClient();
    let oldParentRows: ChildSessionWire[] = [
      wireChild("c_old", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 120,
        display_activity: { state: "working", observed_at_ms: 1000 },
      }),
      wireChild("c_reused", {
        busy: false,
        current_task_status: "completed",
        created_at: 110,
        display_activity: { state: "done", observed_at_ms: 1000 },
      }),
    ];
    const nextParentRows: ChildSessionWire[] = [
      wireChild("c_moved_work", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 220,
        display_activity: { state: "working", observed_at_ms: 3000 },
      }),
      wireChild("c_moved_wait", {
        busy: false,
        current_task_status: "completed",
        created_at: 210,
        display_activity: { state: "test-queued", test: "queued", ahead: 1, observed_at_ms: 3000 },
      }),
    ];

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        return jsonResponse({ object: "list", data: oldParentRows, has_more: false });
      }
      if (url.startsWith("/v1/sessions/conv_parent_next/child_sessions")) {
        return jsonResponse({ object: "list", data: nextParentRows, has_more: false });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        return jsonResponse({
          c_reused: { state: "done", observed_at_ms: 1000 },
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent_next/child_activity")) {
        return jsonResponse({
          c_moved_wait: { state: "test-queued", test: "queued", ahead: 1, observed_at_ms: 3100 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const view = renderPanel(client, "conv_parent");
    await waitFor(() => expect(childRows(view.container, "c_old")).toHaveLength(1));

    // Same-child reuse after prior done rejects late done from old dispatch.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_reused",
      child: {
        id: "c_reused",
        busy: true,
        current_task_status: "in_progress",
        display_activity: { state: "working", observed_at_ms: 2000 },
      },
    });
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_reused",
      child: {
        id: "c_reused",
        busy: false,
        current_task_status: "completed",
        display_activity: { state: "done", observed_at_ms: 1000 },
      },
    });
    await waitFor(() => {
      expectRowState(view.container, "c_reused", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
    });

    // Archive c_old and replace with c_replacement; late SSE for c_old must not re-insert it.
    oldParentRows = [
      wireChild("c_replacement", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 130,
        display_activity: { state: "working", observed_at_ms: 2500 },
      }),
      wireChild("c_reused", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 110,
        display_activity: { state: "working", observed_at_ms: 2000 },
      }),
    ];
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_old",
      child: { id: "c_old", archived: true, archived_at: 1_700_000_000, busy: false },
    });
    await waitFor(() => expect(childRows(view.container, "c_old")).toHaveLength(0));

    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_old",
      child: { id: "c_old", busy: false, current_task_status: "completed" },
    });
    emitWireEvent("session.created", {
      type: "session.created",
      conversation_id: "conv_parent",
      child_session_id: "c_replacement",
      parent_session_id: "conv_parent",
    });
    await waitFor(() => {
      expect(childRows(view.container, "c_old")).toHaveLength(0);
      expectRowState(view.container, "c_replacement", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
    });

    // Parent rotation moves children onto conv_parent_next cleanly.
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    emitWireEvent("session.superseded", {
      type: "session.superseded",
      conversation_id: "conv_parent",
      target_conversation_id: "conv_parent_next",
      reason: "clear",
    });
    expect(useChatStore.getState().redirectToConversationId).toBe("conv_parent_next");
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: childSessionsQueryKey("conv_parent") });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: childSessionsQueryKey("conv_parent_next"),
    });

    emitWireEvent("session.created", {
      type: "session.created",
      conversation_id: "conv_parent_next",
      child_session_id: "c_moved_work",
      parent_session_id: "conv_parent_next",
    });
    view.rerender(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/c/conv_parent_next"]}>
          <TooltipProvider delayDuration={0}>
            <SubagentsPanel conversationId="conv_parent_next" rootSessionId="conv_parent_next" />
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => {
      expectRowState(view.container, "c_moved_work", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
      expectRowState(view.container, "c_moved_wait", {
        activity: "test-queued",
        label: "Tests queued",
        reasonContains: "#1",
        spins: false,
        dimmed: false,
      });
    });
  });

  it("S5: degrades stale rows on list/activity errors, omitted IDs, and malformed payloads", async () => {
    const client = createClient();
    let listFetches = 0;
    let activityFetches = 0;

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        listFetches += 1;
        if (listFetches === 1) {
          return jsonResponse({
            object: "list",
            data: [
              wireChild("c_work", {
                busy: true,
                current_task_status: "in_progress",
                created_at: 130,
                display_activity: { state: "working", observed_at_ms: 1000 },
              }),
              wireChild("c_wait_a", {
                busy: false,
                current_task_status: "completed",
                created_at: 120,
                display_activity: {
                  state: "test-queued",
                  test: "queued",
                  ahead: 1,
                  observed_at_ms: 1000,
                },
              }),
              wireChild("c_wait_b", {
                busy: false,
                current_task_status: "completed",
                created_at: 115,
                display_activity: { state: "testing", test: "running", observed_at_ms: 1000 },
              }),
              wireChild("c_done", {
                busy: false,
                current_task_status: "completed",
                created_at: 110,
                display_activity: { state: "done", observed_at_ms: 1000 },
              }),
            ],
            has_more: false,
          });
        }
        return jsonResponse({}, 500);
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        activityFetches += 1;
        if (activityFetches === 1) {
          // Omit c_wait_b so it must degrade to unverified (never done) while staying eligible.
          return jsonResponse({
            c_wait_a: { state: "test-queued", test: "queued", ahead: 1, observed_at_ms: 2000 },
            c_done: { state: "done", observed_at_ms: 2000 },
          });
        }
        if (activityFetches === 2) {
          // Recover previously omitted c_wait_b on the next refresh.
          return jsonResponse({
            c_wait_a: { state: "test-queued", test: "queued", ahead: 1, observed_at_ms: 2500 },
            c_wait_b: { state: "testing", test: "running", observed_at_ms: 2500 },
            c_done: { state: "done", observed_at_ms: 2500 },
          });
        }
        return jsonResponse({}, 500);
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderPanel(client);
    await waitFor(() => expect(activityFetches).toBe(1));
    await waitFor(() =>
      expect(
        within(childRows(container, "c_wait_b")[0]).getByTestId("subagent-status-avatar"),
      ).toHaveAttribute("data-activity", "unverified"),
    );
    expectRowState(container, "c_wait_b", {
      activity: "unverified",
      label: "Unverified",
      spins: false,
      dimmed: false,
    });
    expectRowState(container, "c_work", {
      activity: "working",
      label: "Working",
      spins: true,
      dimmed: false,
    });

    // Omitted c_wait_b remains eligible and recovers when the next refresh returns it.
    await act(async () => {
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    await waitFor(() =>
      expect(
        within(childRows(container, "c_wait_b")[0]).getByTestId("subagent-status-avatar"),
      ).toHaveAttribute("data-activity", "testing"),
    );
    expectRowState(container, "c_wait_b", {
      activity: "testing",
      label: "Testing",
      spins: false,
      dimmed: false,
    });

    // /child_activity 500 degrades only refreshable rows; non-waiting working stays working.
    await act(async () => {
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    await waitFor(() =>
      expect(
        within(childRows(container, "c_wait_a")[0]).getByTestId("subagent-status-avatar"),
      ).toHaveAttribute("data-activity", "unverified"),
    );
    expectRowState(container, "c_wait_b", {
      activity: "unverified",
      label: "Unverified",
      spins: false,
      dimmed: false,
    });
    expectRowState(container, "c_done", {
      activity: "unverified",
      label: "Unverified",
      spins: false,
      dimmed: false,
    });
    expectRowState(container, "c_work", {
      activity: "working",
      label: "Working",
      spins: true,
      dimmed: false,
    });

    // Malformed display_activity clears c_done to unverified and blocks older done from returning.
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_done",
      child: {
        id: "c_done",
        display_activity: { state: "working", observed_at_ms: 5000, test: "bogus" },
      },
    });
    emitWireEvent("session.child_session.updated", {
      type: "session.child_session.updated",
      conversation_id: "conv_parent",
      child_session_id: "c_done",
      child: {
        id: "c_done",
        display_activity: { state: "done", observed_at_ms: 1000 },
      },
    });
    await waitFor(() => {
      expectRowState(container, "c_done", {
        activity: "unverified",
        label: "Unverified",
        spins: false,
        dimmed: false,
      });
    });

    // /child_sessions 500 degrades stale working and done rows to unverified.
    await act(async () => {
      await client.refetchQueries({ queryKey: childSessionsQueryKey("conv_parent") });
    });
    await waitFor(() => {
      expectRowState(container, "c_work", {
        activity: "unverified",
        label: "Unverified",
        spins: false,
        dimmed: false,
      });
      expectRowState(container, "c_done", {
        activity: "unverified",
        label: "Unverified",
        spins: false,
        dimmed: false,
      });
    });
  });

  it("S6: deduplicates repeated SSE and created events across list rows and graph layout", async () => {
    const client = createClient();
    const activityCalls: string[] = [];

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        return jsonResponse({
          object: "list",
          data: [
            wireChild("c_dup_work", {
              busy: true,
              current_task_status: "in_progress",
              created_at: 120,
              display_activity: { state: "working", observed_at_ms: 1000 },
            }),
            wireChild("c_dup_wait", {
              busy: false,
              current_task_status: "completed",
              created_at: 110,
              display_activity: {
                state: "test-queued",
                test: "queued",
                ahead: 1,
                observed_at_ms: 1000,
              },
            }),
          ],
          has_more: false,
        });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        activityCalls.push(url);
        return jsonResponse({
          c_dup_wait: { state: "test-queued", test: "queued", ahead: 1, observed_at_ms: 1500 },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderPanel(client);
    await waitFor(() => {
      expect(activityCalls).toHaveLength(1);
      expect(client.isFetching()).toBe(0);
      const cached = client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"));
      expect(cached?.find((row) => row.id === "c_dup_wait")?.display_activity?.observed_at_ms).toBe(
        1500,
      );
    });

    // Duplicate snapshot + server fanout + runner partial delta + duplicate created events.
    for (let i = 0; i < 2; i += 1) {
      emitWireEvent("session.child_session.updated", {
        type: "session.child_session.updated",
        conversation_id: "conv_parent",
        child_session_id: "c_dup_work",
        child: {
          id: "c_dup_work",
          busy: true,
          current_task_status: "in_progress",
          display_activity: { state: "working", observed_at_ms: 2000 },
        },
      });
      emitWireEvent("session.child_session.updated", {
        type: "session.child_session.updated",
        conversation_id: "conv_parent",
        child_session_id: "c_dup_wait",
        child: { id: "c_dup_wait", busy: false, current_task_status: "completed" },
      });
      emitWireEvent("session.created", {
        type: "session.created",
        conversation_id: "conv_parent",
        child_session_id: "c_dup_work",
        parent_session_id: "conv_parent",
      });
    }

    await waitFor(() => {
      expect(client.isFetching()).toBe(0);
      const cached = client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"));
      expect(cached?.find((row) => row.id === "c_dup_work")?.display_activity?.observed_at_ms).toBe(
        2000,
      );
      expect(cached?.find((row) => row.id === "c_dup_wait")?.display_activity?.observed_at_ms).toBe(
        1500,
      );
      expect(container.querySelectorAll('[data-testid="subagent-row"]')).toHaveLength(2);
      expectRowState(container, "c_dup_work", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
      expectRowState(container, "c_dup_wait", {
        activity: "test-queued",
        label: "Tests queued",
        reasonContains: "#1",
        spins: false,
        dimmed: false,
      });
    });
    expect(activityCalls).toHaveLength(1);
    expect(activityCalls[0]).toBe("/v1/sessions/conv_parent/child_activity?child_id=c_dup_wait");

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
    expect(layout.nodes.map((node) => node.id)).toEqual([
      "conv_parent",
      "c_dup_work",
      "c_dup_wait",
    ]);
    expect(layout.nodes.find((node) => node.id === "c_dup_work")?.data.activity).toBe("working");
    expect(layout.nodes.find((node) => node.id === "c_dup_wait")?.data.activity).toBe(
      "test-queued",
    );
  });

  it("S7: distinguishes startup queue, releasing, unbound live tests, background work, turn delivered, and legacy rows", async () => {
    const client = createClient();
    const activityCalls: string[] = [];
    let round = 0;

    const initialRows: ChildSessionWire[] = [
      wireChild("c_pool", {
        busy: false,
        current_task_status: null,
        created_at: 160,
        display_activity: {
          state: "queued",
          queue_reason: "pool_full",
          observed_at_ms: 1000,
        },
      }),
      wireChild("c_bg", {
        busy: false,
        current_task_status: "completed",
        created_at: 150,
        display_activity: {
          state: "waiting",
          background: true,
          observed_at_ms: 1000,
        },
      }),
      wireChild("c_test", {
        busy: false,
        current_task_status: "completed",
        created_at: 140,
        display_activity: {
          state: "test-queued",
          test: "queued",
          ahead: 2,
          observed_at_ms: 1000,
        },
      }),
      wireChild("c_done", {
        busy: false,
        current_task_status: "completed",
        created_at: 130,
        display_activity: { state: "done", observed_at_ms: 1000 },
      }),
      wireChild("c_legacy_old", {
        busy: false,
        current_task_status: "completed",
        created_at: 120,
      }),
      wireChild("c_peer", {
        busy: true,
        current_task_status: "in_progress",
        created_at: 110,
        display_activity: {
          state: "peer",
          reply_wait: true,
          target: "worker:review",
          observed_at_ms: 1000,
        },
      }),
    ];

    fetchMock.mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/v1/sessions/conv_parent/child_sessions")) {
        return jsonResponse({ object: "list", data: initialRows, has_more: false });
      }
      if (url.startsWith("/v1/sessions/conv_parent/child_activity")) {
        activityCalls.push(url);
        round += 1;
        if (round === 1) {
          return jsonResponse({
            c_pool: { state: "queued", queue_reason: "releasing", observed_at_ms: 2000 },
            c_bg: { state: "waiting", background: true, observed_at_ms: 2000 },
            c_test: { state: "testing", test: "running", observed_at_ms: 2000 },
            c_done: { state: "done", observed_at_ms: 2000 },
            c_peer: {
              state: "peer",
              reply_wait: true,
              target: "worker:review",
              observed_at_ms: 2000,
            },
          });
        }
        if (round === 2) {
          return jsonResponse({
            c_pool: { state: "working", observed_at_ms: 2500 },
            c_bg: { state: "waiting", background: true, observed_at_ms: 2500 },
            c_test: { state: "testing", test: "running", observed_at_ms: 2500 },
            c_done: { state: "unverified", observed_at_ms: 2500 },
            c_peer: {
              state: "peer",
              reply_wait: true,
              target: "worker:review",
              observed_at_ms: 2500,
            },
          });
        }
        return jsonResponse({
          c_done: { state: "testing", test: "running", observed_at_ms: 3000 },
          c_bg: { state: "waiting", background: true, observed_at_ms: 3000 },
          c_test: { state: "testing", test: "running", observed_at_ms: 3000 },
          c_peer: {
            state: "peer",
            reply_wait: true,
            target: "worker:review",
            observed_at_ms: 3000,
          },
        });
      }
      return jsonResponse({ object: "list", data: [], has_more: false });
    });

    const { container } = renderPanel(client);
    await waitFor(() => expect(activityCalls).toHaveLength(1));
    expect(activityCalls[0]).toBe(
      "/v1/sessions/conv_parent/child_activity?child_id=c_pool&child_id=c_bg&child_id=c_test&child_id=c_done&child_id=c_peer",
    );

    await waitFor(() =>
      expect(
        within(childRows(container, "c_pool")[0]).getByTestId("subagent-status-avatar"),
      ).toHaveAttribute("data-activity", "queued"),
    );
    expectRowState(container, "c_pool", {
      activity: "queued",
      label: "Queued",
      reasonContains: "Starting from queue",
      iconClass: "lucide-hourglass",
      spins: false,
      dimmed: false,
    });
    expectRowState(container, "c_bg", {
      activity: "waiting",
      label: "Waiting",
      reasonContains: "Background work running",
      spins: false,
      dimmed: false,
    });
    expectRowState(container, "c_test", {
      activity: "testing",
      label: "Testing",
      reasonContains: "Tests running",
      spins: false,
      dimmed: false,
    });
    expectRowState(container, "c_done", {
      activity: "done",
      label: "Done",
      reasonContains: "Turn delivered",
      spins: false,
      dimmed: true,
    });
    expectRowState(container, "c_legacy_old", {
      activity: "unverified",
      label: "Unverified",
      reasonContains: "Insufficient evidence",
      spins: false,
      dimmed: false,
    });
    expectRowState(container, "c_peer", {
      activity: "peer",
      label: "Peer reply",
      reasonContains: "Waiting for worker:review",
      spins: false,
      dimmed: false,
    });
    expect(container.querySelector('[data-testid="subagent-status-label"]')).toBeNull();

    await act(async () => {
      await client.refetchQueries({ queryKey: ["child_activity", "conv_parent"] });
    });
    await waitFor(() => {
      expectRowState(container, "c_pool", {
        activity: "working",
        label: "Working",
        spins: true,
        dimmed: false,
      });
      expectRowState(container, "c_done", {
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
      expectRowState(container, "c_done", {
        activity: "testing",
        label: "Testing",
        reasonContains: "Tests running",
        spins: false,
        dimmed: false,
      });
    });
  });
});
