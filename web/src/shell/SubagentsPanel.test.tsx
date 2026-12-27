import type * as UseChildSessionsModule from "@/hooks/useChildSessions";

import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import {
  BookOpenIcon,
  BotIcon,
  Code2Icon,
  CompassIcon,
  FileTextIcon,
  FlaskConicalIcon,
  ScanSearchIcon,
  SearchIcon,
} from "lucide-react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { type ChildSessionInfo, useChildSessions } from "@/hooks/useChildSessions";
import { useSession } from "@/hooks/useSession";
import { shortenPath } from "./subagentRailGroups";
import { writeOpenSubagentsInPanel } from "@/lib/subagentPanelPreferences";
import type * as UseAgentCostsModule from "@/hooks/useAgentCosts";
import type { AgentCosts } from "@/hooks/useAgentCosts";
import { SubagentPanelOpenerContext } from "./subagentPanelOpener";
import { iconForAgentType, SubagentsPanel } from "./SubagentsPanel";
import type { ChildDisplayActivity } from "./subagentStatus";

const { stopSessionMutate, stopSessionState, hostsState, pastState } = vi.hoisted(() => {
  const mutate = vi.fn();
  return {
    stopSessionMutate: mutate,
    stopSessionState: {
      mutate,
      isPending: false,
      isError: false,
      error: null as Error | null,
    },
    hostsState: { hosts: [] as { host_id: string; name: string }[] },
    pastState: {
      children: [] as { id: string }[],
      isLoading: false,
      error: null as Error | null,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
    },
  };
});

vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  // Keep the real module (MAX_TREE_DEPTH and friends) — only the
  // hooks themselves are replaced.
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: vi.fn(),
  usePastChildSessions: () => pastState,
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: hostsState.hosts }),
}));

// The panel reads costs through this hook; tests set what it returns.
const agentCosts = vi.hoisted(() => ({ current: undefined as AgentCosts | undefined }));
vi.mock("@/hooks/useAgentCosts", async (importOriginal) => ({
  ...(await importOriginal<typeof UseAgentCostsModule>()),
  useAgentCosts: () => ({ data: agentCosts.current }),
}));
vi.mock("@/hooks/useSession", () => ({
  useSession: vi.fn(),
}));

vi.mock("@/hooks/useConversations", () => ({
  useStopSession: () => stopSessionState,
}));

vi.mock("./SubagentsGraphView", () => ({
  SubagentsGraphView: () => <div data-testid="mock-subagents-graph" />,
}));

// Stub the brand logos with plain SVGs so jsdom doesn't have to resolve
// @lobehub/ui's runtime tooltip imports. The assertions prove which icon
// the row selected, independent of the real glyph internals.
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
// Same marker treatment for the local pi glyph so selection assertions stay uniform.
vi.mock("@/components/icons/PiIcon", () => ({
  PiIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="pi" />,
}));
// Brand icon modules are stubbed below; generic sub-agents use Lucide's bot.
const useChildSessionsMock = vi.mocked(useChildSessions);
const useSessionMock = vi.mocked(useSession);

interface RenderOptions {
  /** The conversation in main — used only for active-row highlighting. */
  conversationId?: string;
  /** The root id whose children populate the list. */
  rootSessionId?: string;
}

function renderPanel({
  conversationId = "conv_parent",
  rootSessionId = "conv_parent",
  initialEntries,
}: RenderOptions & { initialEntries?: string[] } = {}) {
  const queryClient = new QueryClient();
  const buildElement = () => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={initialEntries}>
        <TooltipProvider delayDuration={0}>
          <SubagentsPanel conversationId={conversationId} rootSessionId={rootSessionId} />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const result = render(buildElement());
  return { ...result, rerenderPanel: () => result.rerender(buildElement()) };
}

type ChildFixture = ChildSessionInfo & { display_activity?: ChildDisplayActivity | null };

/** Build a full ChildSessionInfo, defaulting the fields a given test
 *  doesn't care about so each case states only what it exercises. */
function childInfo(overrides: Partial<ChildFixture> & { id: string }): ChildFixture {
  return {
    title: null,
    task_summary: null,
    tool: null,
    session_name: null,
    current_task_status: null,
    busy: false,
    last_message_preview: null,
    pending_elicitations_count: 0,
    ...overrides,
  };
}

/** Look up a rendered child row by its session id. */
function childRow(container: HTMLElement, childId: string): HTMLElement {
  const el = container.querySelector<HTMLElement>(`[data-child-session-id="${childId}"]`);
  if (!el) throw new Error(`subagent row ${childId} not rendered`);
  return el;
}

function collapseToggleFor(container: HTMLElement, childId: string): HTMLElement {
  const row = childRow(container, childId);
  const toggle = row
    .closest("li")
    ?.querySelector<HTMLElement>('[data-testid="subagent-collapse-toggle"]');
  if (!toggle) throw new Error(`collapse toggle for ${childId} not rendered`);
  return toggle;
}

/** Expand the root's Subagents zone so its harness-mirror rows render. */
function expandSubagentsZone(container: HTMLElement): void {
  const header = container.querySelector<HTMLElement>('[data-testid="subagent-subagents-zone"]');
  if (!header) throw new Error("subagents zone header not rendered");
  fireEvent.click(header);
}

/** Point useChildSessions at an id-keyed tree of children. The panel
 *  fetches a list per rendered row (the tree levels), so ids absent
 *  from the map — every leaf the recursive rows probe — get no
 *  children, mirroring the real hook's empty default. */
function mockChildTree(tree: Record<string, ChildFixture[]>) {
  useChildSessionsMock.mockImplementation((id) => ({
    children: id !== null ? (tree[id] ?? []) : [],
    isLoading: false,
    error: null,
  }));
}

/** Agent-type → category-icon expectations. Order-sensitive cases (review
 *  before code, test before code) guard the substring precedence. */
const ICON_CASES: [string | null, ReturnType<typeof iconForAgentType>][] = [
  ["Explore", SearchIcon],
  ["deep-researcher", BookOpenIcon],
  ["planner", CompassIcon],
  ["architect", CompassIcon],
  ["code-reviewer", ScanSearchIcon],
  ["pr-test-analyzer", FlaskConicalIcon],
  ["frontend_engineer", Code2Icon],
  // Both halves of the doc/writ branch, so neither sub-condition can be
  // dropped without a test failing.
  ["documentation", FileTextIcon],
  ["technical-writer", FileTextIcon],
  ["general-purpose", BotIcon],
  [null, BotIcon],
];

beforeEach(() => {
  agentCosts.current = undefined;
  useChildSessionsMock.mockReset();
  useSessionMock.mockReset();
  stopSessionMutate.mockReset();
  stopSessionState.isPending = false;
  stopSessionState.isError = false;
  stopSessionState.error = null;
  hostsState.hosts = [];
  pastState.children = [];
  pastState.isLoading = false;
  pastState.error = null;
  pastState.hasNextPage = false;
  pastState.isFetchingNextPage = false;
  pastState.fetchNextPage = vi.fn();
  localStorage.clear();
  // Default: parent's status is idle. Tests override per-case.
  useSessionMock.mockReturnValue({
    session: {
      id: "conv_root",
      agentId: "ag_root",
      agentName: null,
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
      kind: "default",
    },
    isLoading: false,
    error: null,
  });
});

afterEach(() => {
  cleanup();
  localStorage.clear();
});

function CurrentPath() {
  return <output data-testid="current-path">{useLocation().pathname}</output>;
}

describe("SubagentsPanel", () => {
  it("marks the selected list or graph segment with the neutral primary pair", () => {
    mockChildTree({ conv_parent: [] });
    renderPanel();
    const group = screen.getByRole("radiogroup", { name: "Agents view" });
    const list = within(group).getByRole("radio", { name: "List view" });
    const graph = within(group).getByRole("radio", { name: "Graph view" });

    expect(list).toHaveAttribute("aria-checked", "true");
    expect(list).toHaveClass("bg-primary-cta", "text-primary-cta-foreground");
    expect(graph).not.toHaveClass("bg-primary-cta");
    fireEvent.click(graph);
    expect(graph).toHaveAttribute("aria-checked", "true");
    expect(graph).toHaveClass("bg-primary-cta", "text-primary-cta-foreground");
    expect(list).toHaveAttribute("aria-checked", "false");
    expect(list).not.toHaveClass("bg-primary-cta");
  });

  it("loads each child's own session snapshot only when its actions are requested", () => {
    mockChildTree({ conv_parent: [childInfo({ id: "conv_child", title: "Child" })] });
    const { container } = renderPanel();
    expect(useSessionMock).not.toHaveBeenCalledWith("conv_child");

    const row = childRow(container, "conv_child");
    fireEvent.click(row.closest("li")!.querySelector('[data-testid="subagent-row-actions"]')!);
    expect(useSessionMock).toHaveBeenCalledWith("conv_child");
  });

  it("shows each agent's cost, marking estimates, and omits unknown costs", () => {
    mockChildTree({
      conv_parent: [childInfo({ id: "conv_a" }), childInfo({ id: "conv_b" })],
      conv_a: [childInfo({ id: "conv_c" })],
    });
    agentCosts.current = new Map([
      ["conv_parent", { costUsd: 1.5, estimated: false }],
      ["conv_a", { costUsd: 0.4, estimated: false }],
      ["conv_b", { costUsd: null, estimated: false }],
      ["conv_c", { costUsd: 0.25, estimated: true }],
    ]);
    const { container } = renderPanel();

    const costOf = (element: Element | null) =>
      element?.querySelector('[data-testid="subagent-cost"]')?.textContent ?? null;
    expect(costOf(screen.getByTestId("subagent-main-row"))).toBe("$1.50");
    expect(costOf(childRow(container, "conv_a"))).toBe("$0.40");
    expect(costOf(childRow(container, "conv_b"))).toBeNull();
    fireEvent.click(collapseToggleFor(container, "conv_a"));
    expect(costOf(childRow(container, "conv_c"))).toBe("~$0.25");
  });

  it("always renders a 'main' row linking to the root session", () => {
    // No children at all — the panel still shows the main link so
    // the user always has a path back to the parent.
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });

    renderPanel({ rootSessionId: "conv_root" });

    const heading = screen.getByRole("heading", { name: "Agents" });
    expect(heading).toHaveClass("pl-1", "font-medium", "text-ui");
    expect(heading.parentElement).toHaveClass("h-11");
    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveAttribute("href", "/c/conv_root");
    expect(main).toHaveAttribute("data-root-session-id", "conv_root");
    expect(main).toHaveTextContent(/main/i);
    expect(within(main).getByTestId("subagent-main-harness-icon")).toHaveClass(
      "size-8",
      "rounded-xl",
      "border",
    );
    expect(screen.queryByTestId("subagent-row")).toBeNull();
  });

  it("labels the main row with the root agent's name when available", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: "deep-researcher",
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
        kind: "default",
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveTextContent("deep-researcher");
    expect(main).not.toHaveTextContent(/\bmain\b/);
  });

  it("labels native-wrapper main rows with the product name, not the YAML agent name", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: "claude-native-ui",
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveTextContent("Claude Code");
    expect(main).not.toHaveTextContent("claude-native-ui");
    expect(main.querySelector('[data-harness-icon="claude"]')).toHaveClass("size-5");
  });

  it("labels Pi native-wrapper main rows with the product name", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: "pi-native-ui",
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: { "omnigent.wrapper": "pi-native-ui" },
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveTextContent("Pi");
    expect(main).not.toHaveTextContent("pi-native-ui");
  });

  it("shows the root's latest message as the main-row preview", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {},
        items: [
          {
            id: "i1",
            type: "message",
            response_id: "r1",
            status: "completed",
            data: {
              role: "assistant",
              content: [{ type: "output_text", text: "Hello! How can I help you today?" }],
            },
          },
          // A trailing tool call after the message — the preview must skip it
          // and surface the latest *message* text, not the call structure.
          {
            id: "i2",
            type: "function_call",
            response_id: "r1",
            status: "completed",
            data: { name: "sys_os_read", arguments: "{}", call_id: "c1" },
          },
        ],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    expect(screen.getByTestId("subagent-main-preview")).toHaveTextContent(
      "Hello! How can I help you today?",
    );
    // The column layout aligns the preview structurally, without a gutter class.
    expect(screen.getByTestId("subagent-main-preview").className).not.toContain("pl-[");
  });

  it("omits the main-row preview when the root has no message yet", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    // Default useSession mock (beforeEach) returns items: [] — nothing to preview.
    renderPanel({ rootSessionId: "conv_root" });
    expect(screen.queryByTestId("subagent-main-preview")).toBeNull();
  });

  const AGENT_KIND_CASES: {
    name: string;
    labels: Record<string, string>;
    agentName?: string | null;
    expectedKind: string;
  }[] = [
    {
      name: "claude-native wrapper → claude-native marker",
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      expectedKind: "claude-native",
    },
    {
      name: "codex-native wrapper → codex-native marker",
      labels: { "omnigent.wrapper": "codex-native-ui" },
      expectedKind: "codex-native",
    },
    {
      name: "opencode-native wrapper → opencode-native marker",
      labels: { "omnigent.wrapper": "opencode-native-ui" },
      expectedKind: "opencode-native",
    },
    {
      name: "pi-native wrapper → pi-native marker",
      labels: { "omnigent.wrapper": "pi-native-ui" },
      expectedKind: "pi-native",
    },
    {
      name: "nessie agent → nessie marker",
      labels: {},
      agentName: "nessie",
      expectedKind: "nessie",
    },
    {
      name: "no wrapper label → generic agent marker",
      labels: {},
      expectedKind: "agent",
    },
    {
      name: "different wrapper label → generic agent marker",
      labels: { "omnigent.wrapper": "some-other-wrapper" },
      expectedKind: "agent",
    },
  ];

  it.each(AGENT_KIND_CASES)(
    "stamps the main row's data-agent-kind from the parent session's wrapper label / agent name ($name)",
    ({ labels, agentName, expectedKind }) => {
      // The leading icon on the main row swaps between Claude, nessie,
      // and generic based on the parent session's `omnigent.wrapper`
      // label (claude-native) and `agentName` (nessie). We assert via
      // the row's data-agent-kind attribute (set alongside the icon
      // swap) so the test isn't coupled to the SVG internals.
      //
      // Failure of this assertion would mean either the wrapper-
      // label probe drifted from the canonical "claude-code-native-ui"
      // value (matched in Sidebar.tsx and TerminalFirstContext.tsx),
      // or the icon-swap branch on `MainRow` regressed.
      useChildSessionsMock.mockReturnValue({
        children: [],
        isLoading: false,
        error: null,
      });
      useSessionMock.mockReturnValue({
        session: {
          id: "conv_root",
          agentId: "ag_root",
          agentName: agentName ?? null,
          runnerId: null,
          status: "idle",
          createdAt: 0,
          title: null,
          labels,
          items: [],
          pendingElicitations: [],
          permissionLevel: 4,
          parentSessionId: null,
          subAgentName: null,
          kind: "default",
        },
        isLoading: false,
        error: null,
      });

      renderPanel({ rootSessionId: "conv_root" });

      const row = screen.getByTestId("subagent-main-row");
      expect(row).toHaveAttribute("data-agent-kind", expectedKind);
    },
  );

  it("renders a loading state when the initial fetch is in flight", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: true, error: null });

    renderPanel();

    expect(screen.getByText(/Loading/i)).toBeInTheDocument();
  });

  it("renders an error state when the fetch fails with no cached data", () => {
    useChildSessionsMock.mockReturnValue({
      children: [],
      isLoading: false,
      error: new Error("network down"),
    });

    renderPanel();

    expect(screen.getByText(/Failed to load agents/i)).toBeInTheDocument();
  });

  it("renders one row per child session below 'main' and links to each", () => {
    mockChildTree({
      conv_parent: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "conv_child_b",
          title: "frontend_engineer:rail",
          task_summary: null,
          tool: "frontend_engineer",
          session_name: "rail",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: "Inspecting the rail layout",
          pending_elicitations_count: 0,
        },
      ],
    });

    renderPanel();

    // main row first.
    expect(screen.getByTestId("subagent-main-row")).toBeInTheDocument();
    const rows = screen.getAllByTestId("subagent-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveAttribute("href", "/c/conv_child_a");
    expect(rows[1]).toHaveAttribute("href", "/c/conv_child_b");
    // Status-word display (which states show a word vs. a bare dot) is owned
    // by the dedicated "shows the status word only for notable states" test.
  });

  it.each([false, true])(
    "lets the user stop busy work with uncertain activity=%s",
    (nativeActivityUnverified) => {
      mockChildTree({
        conv_root: [
          childInfo({
            id: "conv_stuck",
            title: "claude_code:stuck-worker",
            tool: "claude_code",
            session_name: "stuck-worker",
            native_activity_unverified: nativeActivityUnverified,
            current_task_status: "in_progress",
            busy: true,
          }),
          childInfo({
            id: "conv_done",
            title: "claude_code:finished-worker",
            tool: "claude_code",
            session_name: "finished-worker",
            current_task_status: "completed",
            busy: false,
          }),
        ],
      });

      renderPanel({ rootSessionId: "conv_root" });

      expect(screen.getAllByTestId("stop-subagent")).toHaveLength(1);
      fireEvent.click(screen.getByRole("button", { name: "Stop sub-agent stuck-worker" }));
      expect(screen.getByRole("dialog")).toHaveTextContent(
        "Its conversation and history are kept.",
      );

      fireEvent.click(screen.getByTestId("stop-subagent-confirm"));
      expect(stopSessionMutate).toHaveBeenCalledWith(
        "conv_stuck",
        expect.objectContaining({ onSuccess: expect.any(Function) }),
      );
    },
  );

  it("offers Stop while a sub-agent is launching or awaiting input", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_launching", current_task_status: "launching" }),
        childInfo({
          id: "conv_awaiting",
          busy: true,
          pending_elicitations_count: 1,
        }),
      ],
    });

    renderPanel({ rootSessionId: "conv_root" });

    expect(screen.getByRole("button", { name: /Stop sub-agent conv_launching/ })).toBeVisible();
    expect(screen.getByRole("button", { name: /Stop sub-agent conv_awaiting/ })).toBeVisible();
  });

  it("keeps a failed Stop visible and retryable", () => {
    stopSessionState.isError = true;
    stopSessionState.error = new Error("runner unreachable");
    mockChildTree({
      conv_root: [childInfo({ id: "conv_stuck", busy: true })],
    });

    renderPanel({ rootSessionId: "conv_root" });
    fireEvent.click(screen.getByRole("button", { name: "Stop sub-agent conv_stuck" }));

    expect(screen.getByRole("alert")).toHaveTextContent(/runner unreachable/);
    fireEvent.click(screen.getByTestId("stop-subagent-confirm"));
    expect(stopSessionMutate).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("does not offer the owner-only stop action to a read-only viewer", () => {
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 1,
        parentSessionId: null,
        subAgentName: null,
        kind: "default",
      },
      isLoading: false,
      error: null,
    });
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_shared_stuck",
          title: "claude_code:shared-worker",
          current_task_status: "in_progress",
          busy: true,
        }),
      ],
    });

    renderPanel({ rootSessionId: "conv_root" });

    expect(screen.queryByTestId("stop-subagent")).not.toBeInTheDocument();
  });

  it.each([
    [true, "/c/conv_parent"],
    [false, "/c/conv_child_a"],
  ])("with the panel setting %s, a child-row click lands on %s", (enabled, pathname) => {
    writeOpenSubagentsInPanel(enabled);
    mockChildTree({ conv_parent: [childInfo({ id: "conv_child_a", title: "researcher:auth" })] });
    const opener = vi.fn(() => true);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/c/conv_parent"]}>
          <TooltipProvider>
            <SubagentPanelOpenerContext.Provider value={opener}>
              <SubagentsPanel conversationId="conv_parent" rootSessionId="conv_parent" />
            </SubagentPanelOpenerContext.Provider>
            <CurrentPath />
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByTestId("subagent-row"));

    expect(screen.getByTestId("current-path")).toHaveTextContent(pathname);
    if (enabled) expect(opener).toHaveBeenCalledWith("conv_child_a");
    else expect(opener).not.toHaveBeenCalled();
  });

  it("uses spawned task titles as the primary child-row labels", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_child",
          title: "codex:auth-refactor",
          task_summary: null,
          tool: "codex",
          session_name: "auth-refactor",
        }),
        childInfo({
          id: "conv_title_only",
          title: "codex:fix-sse-error",
          task_summary: null,
          tool: "codex",
          session_name: null,
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const row = childRow(container, "conv_child");
    expect(within(row).getByText("auth-refactor")).toBeInTheDocument();
    expect(within(row).queryByText("codex")).toBeNull();
    const titleOnlyRow = childRow(container, "conv_title_only");
    expect(within(titleOnlyRow).getByText("fix-sse-error")).toBeInTheDocument();
    expect(within(titleOnlyRow).queryByText("codex")).toBeNull();
  });

  it("keeps native Codex collaborator rows labeled by nickname instead of thread id", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_child",
          title: "codex-native-ui-subagent:thread_child_alpha",
          task_summary: null,
          tool: "auth-auditor",
          session_name: "thread_child_alpha",
          labels: { "omnigent.wrapper": "codex-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });
    expandSubagentsZone(container);

    const row = childRow(container, "conv_child");
    expect(within(row).getByText("auth-auditor")).toBeInTheDocument();
    expect(within(row).queryByText("thread_child_alpha")).toBeNull();
  });

  it("labels native Antigravity sub-agent rows by role instead of cascade id", () => {
    // The server titles an agy child ``"<role>:<cascade id>"``, so the rail's
    // first-colon split lands the role in ``tool`` and the UUID in
    // ``session_name``. Without the wrapper registered as a native sub-agent
    // the row took the generic path and rendered that UUID.
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_child",
          title: "App Router Reviewer:1eca7625-9d2f-4c6b-8a31-7f5e2c0d4b8a",
          tool: "App Router Reviewer",
          session_name: "1eca7625-9d2f-4c6b-8a31-7f5e2c0d4b8a",
          labels: { "omnigent.wrapper": "antigravity-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });
    expandSubagentsZone(container);

    const row = childRow(container, "conv_child");
    expect(within(row).getByText("App Router Reviewer")).toBeInTheDocument();
    expect(within(row).queryByText("1eca7625-9d2f-4c6b-8a31-7f5e2c0d4b8a")).toBeNull();
  });

  it("renders native vendor sub-agent children as badge-less mirror rows", () => {
    mockChildTree({
      conv_root: [
        // Claude Task child: session_name is the opaque correlation id; the
        // server resolves the Task description into `tool`, which must win as
        // the row label.
        childInfo({
          id: "conv_claude",
          title: "general-purpose:a09d1dd1d8dbc0151",
          task_summary: null,
          tool: "wave-worker-696",
          session_name: "a09d1dd1d8dbc0151",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
        childInfo({
          id: "conv_codex",
          title: "worker:thread-4",
          task_summary: null,
          tool: "Summarize release notes",
          session_name: "thread-4",
          labels: { "omnigent.wrapper": "codex-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });
    expandSubagentsZone(container);

    const claudeRow = childRow(container, "conv_claude");
    expect(claudeRow).toHaveTextContent("wave-worker-696");
    expect(within(claudeRow).queryByTestId("rail-agent-badge")).toBeNull();
    const codexRow = childRow(container, "conv_codex");
    expect(codexRow).toHaveTextContent("Summarize release notes");
    expect(within(codexRow).queryByTestId("rail-agent-badge")).toBeNull();
  });

  it("uses native logos for Claude Code, Codex, OpenCode, and Kiro child rows", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_codex",
          title: "codex:auth-refactor",
          task_summary: null,
          tool: "codex",
          session_name: "auth-refactor",
          labels: { "omnigent.wrapper": "codex-native-ui" },
        }),
        childInfo({
          id: "conv_opencode",
          title: "opencode:port-auth-refactor",
          task_summary: null,
          tool: "opencode",
          session_name: "port-auth-refactor",
          labels: { "omnigent.wrapper": "opencode-native-ui" },
        }),
        childInfo({
          id: "conv_claude",
          title: "claude_code:review-auth-refactor",
          task_summary: null,
          tool: "claude_code",
          session_name: "review-auth-refactor",
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
        childInfo({
          id: "conv_kiro",
          title: "kiro:harden-auth",
          task_summary: null,
          tool: "kiro",
          session_name: "harden-auth",
          labels: { "omnigent.wrapper": "kiro-native-ui" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const codexRow = childRow(container, "conv_codex");
    expect(codexRow.querySelector('[data-harness-icon="codex"]')).not.toBeNull();
    expect(codexRow.querySelector(".lucide-code-2")).toBeNull();

    const opencodeRow = childRow(container, "conv_opencode");
    expect(opencodeRow.querySelector('[data-harness-icon="opencode"]')).not.toBeNull();
    expect(opencodeRow.querySelector(".lucide-code-2")).toBeNull();

    const claudeRow = childRow(container, "conv_claude");
    expect(claudeRow.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
    expect(claudeRow.querySelector(".lucide-code-2")).toBeNull();

    // Kiro renders its own glyph now, not the borrowed Cursor mark (#1137).
    const kiroRow = childRow(container, "conv_kiro");
    expect(kiroRow.querySelector('[data-harness-icon="kiro"]')).not.toBeNull();
  });

  it("renders no badge for a child whose agent has no configured badge", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_harness", tool: "auth-auditor", harness: "codex-native" }),
        childInfo({ id: "conv_agent", tool: "auth-auditor", agent_name: "claude-native-ui" }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    expect(
      within(childRow(container, "conv_harness")).queryByTestId("rail-agent-badge"),
    ).toBeNull();
    expect(within(childRow(container, "conv_agent")).queryByTestId("rail-agent-badge")).toBeNull();
  });

  it("gives native sub-agent children role/bot icons, not the brand logo", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_generic",
          title: "claude:tell-a-joke",
          tool: "claude",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
        childInfo({
          id: "conv_explore",
          title: "Explore:find-the-bug",
          tool: "Explore",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });
    expandSubagentsZone(container);

    const genericRow = childRow(container, "conv_generic");
    expect(genericRow.querySelector(".lucide-bot")).not.toBeNull();
    expect(genericRow.querySelector('[data-harness-icon="claude"]')).toBeNull();

    const exploreRow = childRow(container, "conv_explore");
    expect(exploreRow.querySelector(".lucide-search")).not.toBeNull();
    expect(exploreRow.querySelector('[data-harness-icon="claude"]')).toBeNull();
  });

  it("uses the configured agent badge, except for bundled members", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_rv: { label: "RV", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_rv", tool: "reviewer", agent_id: "ag_rv" }),
        // A bundled member's bound row belongs to the bundle, so the bundle's
        // configured badge never lands on the member's row.
        childInfo({
          id: "conv_member",
          tool: "reviewer",
          agent_id: "ag_rv",
          sub_agent_name: "researcher",
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    expect(
      within(childRow(container, "conv_rv")).getByTestId("rail-agent-badge"),
    ).toHaveTextContent("RV");
    expect(within(childRow(container, "conv_member")).queryByTestId("rail-agent-badge")).toBeNull();
  });

  it("uses a native sub-agent's role for its icon while keeping its nickname as the label", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_claude_explore",
          title: "Explore:find-the-bug",
          tool: "Explore",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
        childInfo({
          id: "conv_codex_researcher",
          title: "codex-native-ui-subagent:thread-1",
          tool: "Archimedes",
          labels: {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.agent_role": "researcher",
          },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });
    expandSubagentsZone(container);

    const claudeRow = childRow(container, "conv_claude_explore");
    expect(claudeRow.querySelector('[data-harness-icon="claude"]')).toBeNull();
    expect(claudeRow.querySelector(".lucide-search")).not.toBeNull();

    const codexRow = childRow(container, "conv_codex_researcher");
    expect(codexRow).toHaveTextContent("Archimedes");
    expect(codexRow.querySelector('[data-harness-icon="codex"]')).toBeNull();
    expect(codexRow.querySelector(".lucide-bot")).toBeNull();
    expect(codexRow.querySelector(".lucide-book-open")).not.toBeNull();
  });

  it("uses a user-picked host colour on the row bar and an automatic one otherwise", () => {
    localStorage.setItem("omnigent:host-colors", JSON.stringify({ "host-1": "purple" }));
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_h1", tool: "reviewer", host_id: "host-1" }),
        childInfo({ id: "conv_h2", tool: "reviewer", host_id: "host-2" }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    // Real ACTIVE-zone rows carry the host colour bar, driven by the same var.
    const row = childRow(container, "conv_h1");
    expect(row).toHaveClass("host-color");
    expect(row.style.boxShadow).toContain("inset 3px 0 0 var(--host-color)");
    expect(row.style.getPropertyValue("--host-color-light")).toBe("#8250df");
    const automatic = childRow(container, "conv_h2");
    expect(automatic.style.getPropertyValue("--host-color-light")).not.toBe("");
    expect(automatic.style.getPropertyValue("--host-color-light")).not.toBe("#8250df");
  });

  it("never invents a badge from the tool name", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_custom: { label: "CU", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_custom",
          title: "codex:custom-review",
          task_summary: null,
          tool: "codex",
          session_name: "custom-review",
          agent_id: "ag_custom",
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const row = childRow(container, "conv_custom");
    expect(row.querySelector('[data-harness-icon="codex"]')).toBeNull();
    expect(row.querySelector('[data-testid="subagent-agent-avatar"] svg')).not.toBeNull();
    const badge = within(row).getByTestId("rail-agent-badge");
    // The configured row for the bound agent decides, not the "codex" tool name.
    expect(badge).toHaveTextContent("CU");
    expect(badge).toHaveAttribute("title", "codex");
  });

  it("uses the pi glyph for pi child rows, matched by exact tool name", () => {
    mockChildTree({
      conv_root: [
        // Scaffold pi worker: no wrapper label by design, so the spawn
        // title's agent-type head ("pi", surfaced as tool) is the signal.
        childInfo({
          id: "conv_pi",
          title: "pi:review-auth",
          task_summary: null,
          tool: "pi",
          session_name: "review-auth",
        }),
        // Near-miss agent name containing "pi" — must stay generic.
        childInfo({
          id: "conv_pipeline",
          title: "pipeline:build",
          task_summary: null,
          tool: "pipeline",
          session_name: "build",
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    // The pi glyph proves the row matched the scaffold child by agent name;
    // a generic bot icon here means the pi branch was dropped or mis-keyed.
    const piRow = childRow(container, "conv_pi");
    expect(piRow.querySelector('[data-harness-icon="pi"]')).not.toBeNull();

    // A substring match (e.g. tool.includes("pi")) would wrongly brand this
    // row; it must fall back to the generic bot icon.
    const pipelineRow = childRow(container, "conv_pipeline");
    expect(pipelineRow.querySelector('[data-harness-icon="pi"]')).toBeNull();
    expect(pipelineRow.querySelector(".lucide-bot")).not.toBeNull();
  });

  it("native wrapper labels outrank the pi tool-name match", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_native_pi",
          title: "pi:port-fix",
          task_summary: null,
          tool: "pi",
          session_name: "port-fix",
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    // The wrapper label is authoritative identity: a native child keeps its
    // native glyph even when its tool name collides with "pi".
    const row = childRow(container, "conv_native_pi");
    expect(row.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
    expect(row.querySelector('[data-harness-icon="pi"]')).toBeNull();
  });

  it("fetches child sessions without polling (push-driven via watch-set)", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });

    renderPanel({ rootSessionId: "conv_root" });

    expect(useChildSessionsMock).toHaveBeenCalledWith("conv_root");
    expect(useChildSessionsMock).not.toHaveBeenCalledWith("conv_root", expect.any(Number));
  });

  it("highlights the main row when conversationId === rootSessionId (on the parent)", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });

    renderPanel({ conversationId: "conv_root", rootSessionId: "conv_root" });

    // Split-and-contain rather than regex so we don't false-match
    // ``hover:bg-accent/60`` on the inactive base style.
    expect(screen.getByTestId("subagent-main-row").className.split(/\s+/)).toContain("bg-accent");
  });

  it("highlights the matching child row when viewing a sibling", () => {
    mockChildTree({
      conv_root: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "conv_child_b",
          title: "frontend_engineer:rail",
          task_summary: null,
          tool: "frontend_engineer",
          session_name: "rail",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    });

    // User is viewing child_a; the rail still keys off the root so
    // we see both siblings, with child_a highlighted.
    renderPanel({ conversationId: "conv_child_a", rootSessionId: "conv_root" });

    expect(screen.getByTestId("subagent-main-row").className.split(/\s+/)).not.toContain(
      "bg-accent",
    );
    const rows = screen.getAllByTestId("subagent-row");
    expect(rows[0].className.split(/\s+/)).toContain("bg-accent");
    expect(rows[1].className.split(/\s+/)).not.toContain("bg-accent");
  });

  it("renders a failed status avatar and visible label for a failed child", () => {
    mockChildTree({
      conv_parent: [
        {
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "failed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    });

    renderPanel();

    const row = screen.getByTestId("subagent-row");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(within(row).getByTestId("subagent-status-label")).toHaveTextContent("Failed");
    expect(within(row).getByTestId("subagent-status-reason")).toHaveTextContent(
      "Stopped with an error",
    );
    expect(avatar).toHaveAttribute("aria-label", "Failed: Stopped with an error");
    expect(avatar).toHaveAttribute("data-activity", "failed");
    expect(avatar.querySelector(".lucide-circle-alert")).not.toBeNull();
  });

  it("renders a child with last_task_error as failed and exposes the error detail", () => {
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          last_task_error: {
            code: "required_terminal_exited",
            message:
              "\nRequired terminal exited unexpectedly; the session runtime is no longer available.\ncommand: worker-cli",
          },
        }),
      ],
    });

    const { container } = renderPanel();

    const row = childRow(container, "conv_child");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(within(row).getByTestId("subagent-status-label")).toHaveTextContent("Failed");
    expect(within(row).getByTestId("subagent-status-reason")).toHaveTextContent(
      "Required terminal exited unexpectedly; the session runtime is no longer available.",
    );
    expect(avatar).toHaveAttribute(
      "aria-label",
      "Failed: Required terminal exited unexpectedly; the session runtime is no longer available.",
    );
  });

  it.each([
    ["runner_disconnected", "Runner disconnected unexpectedly."],
    ["runner_failed_to_start", "runner exited before the first turn"],
  ])("renders a neutral disconnected avatar for the runner-disconnect code %s", (code, message) => {
    // Option B: a runner that merely disconnected/exited is NOT a task
    // failure. The child summary still collapses to current_task_status
    // "failed", but last_task_error.code carries the disconnect cause, so
    // the row must branch to the quiet disconnected dot before the red
    // "Failed" pill. The dot shows NO inline word — the cause lives in the
    // tooltip — and uses the neutral grey --muted-foreground token, never
    // the shared amber --warning.
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "failed",
          last_task_error: { code, message },
        }),
      ],
    });

    const { container } = renderPanel();

    const row = childRow(container, "conv_child");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(within(row).getByTestId("subagent-status-label")).toHaveTextContent("Disconnected");
    expect(within(row).getByTestId("subagent-status-reason")).toHaveTextContent(message);
    expect(row).not.toHaveTextContent(/Failed/);
    expect(avatar).toHaveAttribute("data-activity", "disconnected");
    expect(avatar).not.toHaveClass("text-warning", "text-destructive");
    expect(avatar.querySelector(".lucide-unplug")).not.toBeNull();
    expect(avatar).toHaveAttribute("aria-label", `Disconnected: ${message}`);
  });

  it("keeps rendering red 'Failed' for a genuine task failure (non-disconnect code)", () => {
    // Guard the hard constraint: only runner-disconnect/exit codes become
    // "Disconnected"; any other error code is a real failure and stays red.
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "failed",
          last_task_error: { code: "tool_error", message: "Tool raised ValueError" },
        }),
      ],
    });

    const { container } = renderPanel();

    const row = childRow(container, "conv_child");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(within(row).getByTestId("subagent-status-label")).toHaveTextContent("Failed");
    expect(row).not.toHaveTextContent(/Disconnected/);
    expect(avatar).toHaveAttribute("data-activity", "failed");
    expect(avatar.querySelector(".lucide-circle-alert")).not.toBeNull();
  });

  it.each([
    ["runner_disconnected", "Runner disconnected unexpectedly."],
    ["runner_failed_to_start", "runner exited before the first turn"],
  ])(
    "does not add a status avatar to the main harness for runner-disconnect code %s",
    (code, message) => {
      // The session snapshot collapses a runner exit to status "failed" but
      // preserves the cause in lastTaskError.code (runner_failed_to_start /
      // runner_disconnected). The main row must branch on it to render the
      // quiet grey disconnected dot rather than the red "Failed" pill.
      // Parametrized over BOTH disconnect codes, mirroring the child-row
      // it.each above so neither code can regress on the main row.
      useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
      useSessionMock.mockReturnValue({
        session: {
          id: "conv_root",
          agentId: "ag_root",
          agentName: null,
          runnerId: null,
          status: "failed",
          lastTaskError: { code, message },
          createdAt: 0,
          title: null,
          labels: {},
          items: [],
          pendingElicitations: [],
          permissionLevel: 4,
          parentSessionId: null,
          subAgentName: null,
        },
        isLoading: false,
        error: null,
      } as unknown as ReturnType<typeof useSession>);

      renderPanel({ rootSessionId: "conv_root" });

      const mainRow = screen.getByTestId("subagent-main-row");
      expect(mainRow).not.toHaveTextContent(/Disconnected/);
      expect(mainRow).not.toHaveTextContent(/Failed/);
      expect(within(mainRow).queryByTestId("subagent-status-avatar")).toBeNull();
    },
  );

  it("does not add a failure avatar to the main harness", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: null,
        runnerId: null,
        status: "failed",
        lastTaskError: { code: "turn_error", message: "turn setup failed" },
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
        kind: "default",
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    const mainRow = screen.getByTestId("subagent-main-row");
    expect(mainRow).not.toHaveTextContent(/Failed/);
    expect(mainRow).not.toHaveTextContent(/Disconnected/);
    expect(within(mainRow).queryByTestId("subagent-status-avatar")).toBeNull();
  });

  it("does not add a working avatar to the main harness", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: null,
        runnerId: null,
        status: "running",
        kind: "default",
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    });

    renderPanel({ rootSessionId: "conv_root" });

    const mainRow = screen.getByTestId("subagent-main-row");
    expect(mainRow.querySelector('[data-testid="running-dot"]')).toBeNull();
    expect(mainRow).not.toHaveTextContent(/Working/i);
    expect(within(mainRow).queryByTestId("subagent-status-avatar")).toBeNull();
  });

  it("shows the status reason on the second line and keeps the preview in the tooltip", async () => {
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_child",
          title: "researcher:auth",
          tool: "researcher",
          session_name: "auth",
          display_activity: { state: "working", observed_at_ms: 1 },
          last_message_preview: "Searching the codebase for references to the old API…",
        }),
      ],
    });

    const { container } = renderPanel();
    const row = childRow(container, "conv_child");
    expect(within(row).getByTestId("subagent-status-reason")).toHaveTextContent("Active work");
    expect(row).not.toHaveTextContent("Searching the codebase for references to the old API…");

    fireEvent.focus(row);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Searching the codebase for references to the old API…");
  });

  it("renders distinct status icons and rotates only confirmed working", () => {
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "c_work",
          tool: "researcher",
          display_activity: { state: "working", observed_at_ms: 1 },
        }),
        childInfo({
          id: "c_launch",
          tool: "researcher",
          display_activity: { state: "launching", observed_at_ms: 1 },
        }),
        childInfo({
          id: "c_done",
          tool: "researcher",
          display_activity: { state: "done", observed_at_ms: 1 },
        }),
        childInfo({
          id: "c_idle",
          tool: "researcher",
          display_activity: { state: "idle", observed_at_ms: 1 },
        }),
        childInfo({ id: "c_cancel", tool: "researcher", current_task_status: "cancelled" }),
        childInfo({ id: "c_fail", tool: "researcher", current_task_status: "failed" }),
        childInfo({
          id: "c_legacy",
          tool: "researcher",
          busy: true,
          current_task_status: "in_progress",
        }),
      ],
    });

    const { container } = renderPanel();

    const avatarOf = (id: string) =>
      within(childRow(container, id)).getByTestId("subagent-status-avatar");

    expect(avatarOf("c_work")).toHaveAttribute("data-activity", "working");
    expect(avatarOf("c_work").querySelector("svg")).toHaveClass("motion-safe:animate-spin");
    expect(avatarOf("c_launch")).toHaveAttribute("data-activity", "launching");
    expect(avatarOf("c_launch").querySelector("svg")).not.toHaveClass("motion-safe:animate-spin");
    expect(avatarOf("c_done").querySelector(".lucide-check")).not.toBeNull();
    expect(avatarOf("c_idle").querySelector(".lucide-coffee")).not.toBeNull();
    expect(avatarOf("c_cancel")).toHaveAttribute("data-activity", "cancelled");
    expect(avatarOf("c_fail")).toHaveAttribute("data-activity", "failed");
    expect(avatarOf("c_fail").querySelector(".lucide-circle-alert")).not.toBeNull();
    expect(avatarOf("c_legacy")).toHaveAttribute("data-activity", "unverified");
    expect(avatarOf("c_legacy").querySelector("svg")).not.toHaveClass("motion-safe:animate-spin");

    expect(container.querySelector(".bg-amber-500")).toBeNull();
    expect(container.querySelector(".bg-emerald-500")).toBeNull();
    expect(container.querySelector(".bg-red-500")).toBeNull();
  });

  it("surfaces an awaiting-input status avatar for a child parked on an elicitation", () => {
    mockChildTree({
      conv_parent: [
        // Parked on a prompt while its turn is still live (busy=true).
        // Awaiting must outrank busy so the user sees it needs input.
        childInfo({
          id: "c_await",
          tool: "researcher",
          busy: true,
          pending_elicitations_count: 1,
        }),
      ],
    });

    const { container } = renderPanel();

    const row = childRow(container, "c_await");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(within(row).getByTestId("subagent-status-label")).toHaveTextContent("Needs response");
    expect(within(row).getByTestId("subagent-status-reason")).toHaveTextContent(
      "Waiting for your reply",
    );
    expect(avatar).toHaveAttribute("aria-label", "Needs response: Waiting for your reply");
    expect(avatar).toHaveAttribute("data-activity", "awaiting");
    expect(avatar.querySelector(".lucide-circle-question-mark")).not.toBeNull();
    expect(avatar.querySelector("svg")).not.toHaveClass("motion-safe:animate-spin");
    expect(row.querySelector('[data-testid="running-dot"]')).toBeNull();
  });

  it("shows localized status labels and reasons while preserving accessible labels", () => {
    mockChildTree({
      conv_parent: [
        childInfo({ id: "c_launch", tool: "researcher", current_task_status: "launching" }),
        childInfo({
          id: "c_work",
          tool: "researcher",
          display_activity: { state: "working", observed_at_ms: 1 },
        }),
        childInfo({ id: "c_done", tool: "researcher", current_task_status: "completed" }),
        childInfo({
          id: "c_idle",
          tool: "researcher",
          display_activity: { state: "idle", observed_at_ms: 1 },
        }),
        childInfo({ id: "c_cancel", tool: "researcher", current_task_status: "cancelled" }),
      ],
    });

    const { container } = renderPanel();

    const expectStatus = (id: string, label: string, reason: string) => {
      const row = childRow(container, id);
      expect(within(row).getByTestId("subagent-status-label")).toHaveTextContent(label);
      expect(within(row).getByTestId("subagent-status-reason")).toHaveTextContent(reason);
      expect(within(row).getByTestId("subagent-status-avatar")).toHaveAttribute(
        "aria-label",
        `${label}: ${reason}`,
      );
    };
    expectStatus("c_launch", "Launching", "Starting up");
    expectStatus("c_work", "Working", "Active work");
    expectStatus("c_done", "Unverified", "Status unconfirmed");
    expectStatus("c_idle", "Idle", "No active work");
    expectStatus("c_cancel", "Cancelled", "Work cancelled");
  });

  it("shows parallel question and test work and test rank alongside working", () => {
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "c_parallel",
          tool: "researcher",
          display_activity: {
            state: "working",
            observed_at_ms: 1,
            needs_response: true,
            test: "running",
          },
        }),
        childInfo({
          id: "c_tests",
          tool: "researcher",
          display_activity: { state: "test-queued", observed_at_ms: 1, ahead: 3 },
        }),
      ],
    });

    const { container } = renderPanel();

    const parallel = childRow(container, "c_parallel");
    expect(within(parallel).getByTestId("subagent-status-label")).toHaveTextContent("Working");
    expect(within(parallel).getByTestId("subagent-status-reason")).toHaveTextContent(
      "Needs response · Tests running",
    );
    const tests = childRow(container, "c_tests");
    expect(within(tests).getByTestId("subagent-status-label")).toHaveTextContent("Tests queued");
    expect(within(tests).getByTestId("subagent-status-reason")).toHaveTextContent("#3");
  });

  it("renders the status avatar before the title-line agent avatar", () => {
    mockChildTree({
      conv_parent: [childInfo({ id: "c_agent", tool: "researcher" })],
    });

    const { container } = renderPanel();

    const row = childRow(container, "c_agent");
    const statusAvatar = within(row).getByTestId("subagent-status-avatar");
    const agentAvatar = within(row).getByTestId("subagent-agent-avatar");
    expect(statusAvatar.nextElementSibling).toContainElement(agentAvatar);
    expect(agentAvatar.parentElement).toHaveTextContent("researcher");
  });

  it("de-emphasizes settled (done/idle) rows, but never the working or active row", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "c_work",
          tool: "researcher",
          display_activity: { state: "working", observed_at_ms: 1 },
        }),
        childInfo({ id: "c_done", tool: "researcher", current_task_status: "completed" }),
        childInfo({
          id: "c_idle",
          tool: "researcher",
          display_activity: { state: "idle", observed_at_ms: 1 },
        }),
      ],
    });

    // Viewing c_done makes it the active row; active must win over dimming.
    const { container } = renderPanel({ conversationId: "c_done", rootSessionId: "conv_root" });

    // Working stays full-strength so it dominates the list.
    expect(childRow(container, "c_work").className.split(/\s+/)).not.toContain("opacity-60");
    // Only the name dims. The settled status and reason keep their contrast.
    const idle = childRow(container, "c_idle");
    expect(idle).not.toHaveClass("opacity-60");
    expect(within(idle).getByText("researcher")).toHaveClass("opacity-60");
    // Settled row you're viewing is not dimmed (active beats dim).
    expect(childRow(container, "c_done").className.split(/\s+/)).not.toContain("opacity-60");
  });

  it("shows the configured badge on a child row and nothing without one", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_explore: { label: "EX", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    mockChildTree({
      conv_parent: [
        childInfo({ id: "c_explore", tool: "Explore", agent_id: "ag_explore", busy: true }),
        childInfo({ id: "c_code", tool: "frontend_engineer", busy: true }),
      ],
    });

    const { container } = renderPanel();

    expect(
      within(childRow(container, "c_explore")).getByTestId("rail-agent-badge"),
    ).toHaveTextContent("EX");
    expect(within(childRow(container, "c_code")).queryByTestId("rail-agent-badge")).toBeNull();
  });

  it("aligns the reason line structurally under the title with or without a badge", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_badged: { label: "BD", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "c_badged",
          tool: "reviewer",
          agent_id: "ag_badged",
          display_activity: { state: "working", observed_at_ms: 1 },
        }),
        childInfo({
          id: "c_plain",
          tool: "reviewer",
          display_activity: { state: "working", observed_at_ms: 1 },
        }),
      ],
    });

    const { container } = renderPanel();

    const badged = childRow(container, "c_badged");
    expect(within(badged).getByTestId("rail-agent-badge")).toBeInTheDocument();
    // The column layout aligns the secondary line past the avatar/badge
    // structurally: it is the next sibling of the title line holding them.
    const badgedColumn = badged.querySelector(".min-w-0.flex-1") as HTMLElement;
    const badgedTitleLine = badgedColumn.firstElementChild as HTMLElement;
    expect(within(badgedTitleLine).getByTestId("rail-agent-badge")).toBeInTheDocument();
    const badgedPreview = badged.querySelector("p");
    expect(badgedPreview).not.toBeNull();
    expect(badgedPreview?.className).not.toContain("pl-[");
    expect(badgedTitleLine.nextElementSibling).toBe(badgedPreview);
    // Without a badge the preview keeps the same structural alignment.
    const plain = childRow(container, "c_plain");
    expect(within(plain).queryByTestId("rail-agent-badge")).toBeNull();
    expect(plain.querySelector("p")?.className).not.toContain("pl-[");
  });

  it("renders a distinct, role-specific icon per agent type", () => {
    mockChildTree({
      conv_parent: [
        childInfo({ id: "c_explore", tool: "Explore", busy: true }),
        childInfo({ id: "c_code", tool: "frontend_engineer", busy: true }),
      ],
    });

    const { container } = renderPanel();

    // The "all Explore look alike" fix: distinct roles get distinct glyphs,
    // and the icon is actually wired into the row. (Exact type→icon mapping
    // is verified by the it.each unit test below.) Comparing class inequality
    // avoids hardcoding lucide's internal names; if the map regressed to one
    // icon for all types, the two classes would be equal and this would fail.
    // Skip the decorative nesting connector (shared by every row) and assert
    // on the role icon, which is what varies per agent type.
    const exploreIcon = childRow(container, "c_explore").querySelector(
      '[data-testid="subagent-agent-avatar"] svg',
    );
    const codeIcon = childRow(container, "c_code").querySelector(
      '[data-testid="subagent-agent-avatar"] svg',
    );
    expect(exploreIcon).not.toBeNull();
    expect(codeIcon).not.toBeNull();
    expect(exploreIcon?.getAttribute("class")).not.toEqual(codeIcon?.getAttribute("class"));
  });

  it("strips session-scoped search params from rail navigation hrefs", () => {
    // Regression guard for the bug where clicking a sub-agent row
    // preserved the previous session's ``?file=…`` query param. The
    // conversation-switch effect in AppShell would then re-open the
    // file viewer for that path against the new session — yanking
    // the user into the file rail unexpectedly.
    //
    // The fix strips ``file``/``diff``/``comment``/``view`` on rail
    // Links (both ``main`` and child rows). We assert via the
    // rendered href: react-router-dom resolves ``<Link to={{
    // pathname, search }}>`` to ``<a href="pathname?search">``, so a
    // stale session param must not appear in the href.
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_child_a",
          tool: "researcher",
          session_name: "auth",
        }),
      ],
    });

    renderPanel({
      rootSessionId: "conv_root",
      // Simulate stale session-scoped params carried over from the
      // previous session — the bug condition the fix targets. All five
      // are listed so any regression that drops a key from the shared
      // session-scoped search-param list surfaces here.
      initialEntries: [
        "/c/conv_root?file=existing.txt&diff=1&comment=c1&view=changed&message=msg_1",
      ],
    });

    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveAttribute("href", "/c/conv_root");
    expect(main.getAttribute("href")).not.toContain("?");

    const child = screen.getByTestId("subagent-row");
    expect(child).toHaveAttribute("href", "/c/conv_child_a");
    expect(child.getAttribute("href")).not.toContain("?");
  });

  it("preserves global search params (?debug=1) across rail navigation", () => {
    // Regression guard: ``?debug=1`` powers ``useDebugMode()`` which
    // reveals execution-log entries in the rail. The earlier fix
    // cleared all search params on rail navigation, which silently
    // turned debug mode off when switching agents. Only the
    // session-scoped params should be stripped — anything else
    // (debug, future global flags) must survive.
    mockChildTree({
      conv_root: [childInfo({ id: "conv_child_a", tool: "researcher" })],
    });

    renderPanel({
      rootSessionId: "conv_root",
      initialEntries: ["/c/conv_root?file=foo.txt&debug=1"],
    });

    // Both rows must keep ``?debug=1`` while dropping ``file=``.
    const main = screen.getByTestId("subagent-main-row");
    expect(main.getAttribute("href")).toBe("/c/conv_root?debug=1");

    const child = screen.getByTestId("subagent-row");
    expect(child.getAttribute("href")).toBe("/c/conv_child_a?debug=1");
  });

  it.each(ICON_CASES)("maps agent type %s to its category icon", (tool, expected) => {
    // Substring precedence matters: "code-reviewer" must hit review before
    // code, "pr-test-analyzer" must hit test — a wrong branch order regresses.
    expect(iconForAgentType(tool)).toBe(expected);
  });

  it("shows instance names for user-added and normal spawned sub-agents", () => {
    // A user-added agent ("ui:<agent>:<name>" title) should display the name
    // the user typed (e.g. "jimmy"), NOT the agent type — the user named this
    // instance and the icon already conveys the type. Normal LLM-spawned
    // sub-agents use the same display rule: show the explicit task label, not
    // the raw sub-agent type. Regression guard for the reported bugs where
    // rows showed "claude-native-ui", "codex", or "researcher" instead of the
    // meaningful instance label.
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_added",
          title: "ui:claude-native-ui:jimmy",
          task_summary: null,
          tool: "claude-native-ui",
          session_name: "jimmy",
        }),
        childInfo({
          id: "conv_llm",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
        }),
      ],
    });

    const { container } = renderPanel();

    const added = childRow(container, "conv_added");
    expect(added).toHaveTextContent("jimmy");
    expect(added).not.toHaveTextContent("claude-native-ui");
    const llmSpawned = childRow(container, "conv_llm");
    expect(llmSpawned).toHaveTextContent("auth");
    expect(llmSpawned).not.toHaveTextContent("researcher");
  });

  it("shows the Task description for Claude Code sub-agents, never the hex id", () => {
    // A Claude sub-agent's title is "<agentType>:<subagentId>", a per-parent
    // uniqueness key ending in an opaque hex id. Splitting it left the rail
    // showing bare ids — in a 21-worker wave, 17 indistinguishable rows. The
    // readable label rides on ``tool``: the Task description, else the agent
    // type's trailing segment (plugin-namespaced types carry their own colon).
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_described",
          title: "general-purpose:a09d1dd1d8dbc0151",
          tool: "wave-worker-696",
          session_name: "a09d1dd1d8dbc0151",
          labels: {
            "omnigent.wrapper": "claude-code-native-ui-subagent",
            "omnigent.claude_native.description": "wave-worker-696",
          },
        }),
        childInfo({
          id: "conv_namespaced",
          title: "rpw-published:debug-lead:a361e6a6aa05689cb",
          tool: "debug-lead",
          session_name: "a361e6a6aa05689cb",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel();
    expandSubagentsZone(container);

    const described = childRow(container, "conv_described");
    expect(described).toHaveTextContent("wave-worker-696");
    expect(described).not.toHaveTextContent("a09d1dd1d8dbc0151");
    const namespaced = childRow(container, "conv_namespaced");
    expect(namespaced).toHaveTextContent("debug-lead");
    expect(namespaced).not.toHaveTextContent("a361e6a6aa05689cb");
  });

  it("renders grandchildren and deeper levels indented under their parents", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "conv_child", tool: "researcher", session_name: "auth" })],
      conv_child: [childInfo({ id: "conv_grandchild", tool: "Explore", session_name: "files" })],
      conv_grandchild: [childInfo({ id: "conv_ggchild", tool: "Explore", session_name: "deep" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });
    fireEvent.click(collapseToggleFor(container, "conv_child"));
    fireEvent.click(collapseToggleFor(container, "conv_grandchild"));

    // Depth-first order: each child is followed by its own subtree.
    const rows = screen.getAllByTestId("subagent-row");
    expect(rows.map((r) => r.getAttribute("data-child-session-id"))).toEqual([
      "conv_child",
      "conv_grandchild",
      "conv_ggchild",
    ]);
    expect(childRow(container, "conv_child")).toHaveAttribute("data-depth", "1");
    expect(childRow(container, "conv_grandchild")).toHaveAttribute("data-depth", "2");
    expect(childRow(container, "conv_ggchild")).toHaveAttribute("data-depth", "3");
    // Each level steps its left gutter in by one unit so the rows read
    // as a tree, with each child connector aligned to its parent label.
    const pad = (id: string) => {
      const row = childRow(container, id);
      expect(row.style.paddingLeft).toBe("var(--child-inset)");
      const inset = row.parentElement!.style.getPropertyValue("--child-inset");
      expect(inset).toContain("280px");
      return Number(inset.match(/(\d+)px\)$/)?.[1]);
    };
    expect(pad("conv_grandchild") - pad("conv_child")).toBe(64);
    expect(pad("conv_ggchild") - pad("conv_grandchild")).toBe(90);
  });

  it("uses the circle-dot connector only for first-level leaf nodes", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_leaf", tool: "Explore", session_name: "leaf" }),
        childInfo({ id: "conv_parent", tool: "Explore", session_name: "parent" }),
      ],
      conv_parent: [childInfo({ id: "conv_nested", tool: "Explore", session_name: "nested" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });
    fireEvent.click(collapseToggleFor(container, "conv_parent"));

    const firstLevelConnector = childRow(container, "conv_leaf").querySelector(
      "[data-subagent-connector]",
    );
    expect(firstLevelConnector).toHaveClass("lucide-circle-dot");
    expect(
      childRow(container, "conv_nested").querySelector("[data-subagent-connector]"),
    ).toHaveClass("lucide-corner-down-right");
  });

  it("stops the root dotted guide at the last first-level node", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_first", tool: "Explore", session_name: "first" }),
        childInfo({ id: "conv_last", tool: "Explore", session_name: "last" }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    expect(
      childRow(container, "conv_first")
        .closest("li")
        ?.querySelector('[data-root-guide-segment="lower"]'),
    ).not.toBeNull();
    expect(
      childRow(container, "conv_last")
        .closest("li")
        ?.querySelector('[data-root-guide-segment="lower"]'),
    ).toBeNull();
  });

  it("starts a row's nested subagents collapsed and toggles them independently", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_child", tool: "researcher", session_name: "auth" }),
        childInfo({ id: "conv_leaf", tool: "Explore", session_name: "leaf" }),
      ],
      conv_child: [
        childInfo({
          id: "conv_grandchild",
          tool: "Explore",
          session_name: "files",
          labels: { "omnigent.wrapper": "codex-native-ui-subagent" },
        }),
      ],
      conv_leaf: [childInfo({ id: "conv_other_grandchild", tool: "researcher" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    expect(container.querySelector('[data-child-session-id="conv_grandchild"]')).toBeNull();
    expect(screen.getAllByTestId("subagent-collapse-toggle")).toHaveLength(2);

    const toggle = collapseToggleFor(container, "conv_child");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAttribute("aria-label", "Expand subagents");
    expect(toggle).toHaveClass("size-6");

    fireEvent.click(toggle);

    expect(childRow(container, "conv_grandchild")).toBeInTheDocument();
    expect(childRow(container, "conv_leaf")).toBeInTheDocument();
    expect(container.querySelector('[data-child-session-id="conv_other_grandchild"]')).toBeNull();
    expect(collapseToggleFor(container, "conv_leaf")).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveAttribute("aria-label", "Collapse subagents");

    fireEvent.click(toggle);

    expect(container.querySelector('[data-child-session-id="conv_grandchild"]')).toBeNull();
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAttribute("aria-label", "Expand subagents");
  });

  it("preserves a nested row's expanded state when its parent unmounts it", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "conv_child", tool: "researcher", session_name: "auth" })],
      conv_child: [childInfo({ id: "conv_grandchild", tool: "Explore", session_name: "files" })],
      conv_grandchild: [childInfo({ id: "conv_ggchild", tool: "Explore", session_name: "deep" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const childToggle = collapseToggleFor(container, "conv_child");
    fireEvent.click(childToggle);
    const grandchildToggle = collapseToggleFor(container, "conv_grandchild");

    fireEvent.click(grandchildToggle);
    expect(childRow(container, "conv_ggchild")).toBeInTheDocument();
    expect(grandchildToggle).toHaveAttribute("aria-expanded", "true");

    fireEvent.click(childToggle);
    expect(container.querySelector('[data-child-session-id="conv_grandchild"]')).toBeNull();

    fireEvent.click(childToggle);
    expect(childRow(container, "conv_grandchild")).toBeInTheDocument();
    expect(childRow(container, "conv_ggchild")).toBeInTheDocument();
    expect(collapseToggleFor(container, "conv_grandchild")).toHaveAttribute(
      "aria-expanded",
      "true",
    );
  });

  it("stops fetching and rendering below the depth cap", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "c1", tool: "researcher" })],
      c1: [childInfo({ id: "c2", tool: "researcher" })],
      c2: [childInfo({ id: "c3", tool: "researcher" })],
      // Beyond the cap: must never be fetched or rendered.
      c3: [childInfo({ id: "c4", tool: "researcher" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });
    fireEvent.click(collapseToggleFor(container, "c1"));
    fireEvent.click(collapseToggleFor(container, "c2"));

    expect(
      screen.getAllByTestId("subagent-row").map((r) => r.getAttribute("data-child-session-id")),
    ).toEqual(["c1", "c2", "c3"]);
    // The depth-3 row's child query is disabled (null id) instead of
    // fetching c3's children.
    expect(useChildSessionsMock).toHaveBeenCalledWith(null);
    expect(useChildSessionsMock).not.toHaveBeenCalledWith("c3");
  });

  it("shows the router's model on a routed sub-agent row, and nothing when unrouted", () => {
    // Per-subagent routing visibility: the row carries the short model name
    // the router picked. An unrouted sibling must stay unchanged — the pill
    // would otherwise imply a decision that never happened.
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_routed",
          tool: "researcher",
          routed_model: "databricks-claude-sonnet-5",
        }),
        childInfo({ id: "conv_plain", tool: "researcher" }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const routed = childRow(container, "conv_routed");
    expect(within(routed).getByTestId("subagent-routed-model").textContent).toBe("sonnet");
    expect(
      within(childRow(container, "conv_plain")).queryByTestId("subagent-routed-model"),
    ).toBeNull();
  });

  it("highlights the active grandchild row", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "conv_child", tool: "researcher" })],
      conv_child: [childInfo({ id: "conv_grandchild", tool: "Explore" })],
    });

    const { container } = renderPanel({
      conversationId: "conv_grandchild",
      rootSessionId: "conv_root",
    });
    fireEvent.click(collapseToggleFor(container, "conv_child"));

    expect(childRow(container, "conv_grandchild").className.split(/\s+/)).toContain("bg-accent");
    expect(childRow(container, "conv_child").className.split(/\s+/)).not.toContain("bg-accent");
  });

  it("prefers the child's stored name over the task summary, keeping the summary in the tooltip", async () => {
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_named",
          title: "researcher:auth",
          task_summary: "Investigate",
          tool: "researcher",
          session_name: "auth",
        }),
        // No stored name: the title suffix still wins over the summary.
        childInfo({
          id: "conv_suffix",
          title: "codex:fix-sse",
          task_summary: "Fix the stream",
          tool: "codex",
        }),
      ],
    });

    const { container } = renderPanel();

    const named = childRow(container, "conv_named");
    expect(within(named).getByText("auth")).toBeInTheDocument();
    expect(within(named).queryByText("Investigate")).toBeNull();
    expect(within(childRow(container, "conv_suffix")).getByText("fix-sse")).toBeInTheDocument();

    fireEvent.focus(named);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Investigate");
  });

  it("groups active children by host then cwd, newest first, with counts", () => {
    hostsState.hosts = [
      { host_id: "host-1", name: "laptop" },
      { host_id: "host-2", name: "server" },
    ];
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "a",
          tool: "researcher",
          host_id: "host-1",
          cwd: "/p/one",
          created_at: 10,
        }),
        childInfo({
          id: "b",
          tool: "researcher",
          host_id: "host-1",
          cwd: "/p/two",
          created_at: 30,
        }),
        childInfo({
          id: "c",
          tool: "researcher",
          host_id: "host-2",
          cwd: "/p/one",
          created_at: 20,
        }),
        childInfo({
          id: "d",
          tool: "researcher",
          host_id: "host-1",
          cwd: "/p/one",
          created_at: 40,
        }),
      ],
    });

    const { container } = renderPanel();

    expect(screen.getByTestId("subagent-active-zone")).toHaveTextContent("Active · 4");
    // Hosts by newest child: laptop (40) before server (20), with their counts.
    expect(screen.getAllByTestId("subagent-host-group").map((node) => node.textContent)).toEqual([
      "laptop3",
      "server1",
    ]);
    // Cwds by newest child: laptop's /p/one (40), /p/two (30), then server's /p/one.
    const cwdHeaders = screen.getAllByTestId("subagent-cwd-group");
    expect(cwdHeaders.map((node) => node.textContent)).toEqual(["/p/one", "/p/two", "/p/one"]);
    // Rows newest-created first inside each cwd group.
    expect(
      screen.getAllByTestId("subagent-row").map((row) => row.getAttribute("data-child-session-id")),
    ).toEqual(["d", "a", "b", "c"]);
    expect(container.querySelector('[data-testid="subagent-host-dot"]')).not.toBeNull();
  });

  it("collapses host and cwd groups independently", () => {
    hostsState.hosts = [{ host_id: "host-1", name: "laptop" }];
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "a",
          tool: "researcher",
          host_id: "host-1",
          cwd: "/p/one",
          created_at: 10,
        }),
        childInfo({
          id: "b",
          tool: "researcher",
          host_id: "host-1",
          cwd: "/p/two",
          created_at: 20,
        }),
      ],
    });

    const { container } = renderPanel();

    // Cwds order newest first: /p/two (b) before /p/one (a).
    fireEvent.click(screen.getAllByTestId("subagent-cwd-group")[0]);
    expect(container.querySelector('[data-child-session-id="b"]')).toBeNull();
    expect(container.querySelector('[data-child-session-id="a"]')).not.toBeNull();

    fireEvent.click(screen.getByTestId("subagent-host-group"));
    expect(container.querySelector('[data-child-session-id="a"]')).toBeNull();
    expect(screen.queryByTestId("subagent-cwd-group")).toBeNull();

    // Re-expanding the host restores its cwd groups, with the earlier cwd
    // collapse still in effect.
    fireEvent.click(screen.getByTestId("subagent-host-group"));
    expect(screen.getAllByTestId("subagent-cwd-group")).toHaveLength(2);
    expect(container.querySelector('[data-child-session-id="b"]')).toBeNull();
    expect(container.querySelector('[data-child-session-id="a"]')).not.toBeNull();
  });

  it("splits harness mirrors into a collapsed Subagents zone outside ACTIVE", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "real", tool: "researcher", session_name: "auth" }),
        childInfo({
          id: "mirror",
          title: "Explore:a1",
          tool: "Explore",
          display_activity: { state: "working", observed_at_ms: 1 },
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
        childInfo({
          id: "mirror_launch",
          title: "Explore:a2",
          tool: "Explore",
          display_activity: { state: "launching", observed_at_ms: 1 },
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    // The mirrors are not ACTIVE children and are not rendered while collapsed.
    expect(screen.getByTestId("subagent-active-zone")).toHaveTextContent("Active · 1");
    expect(container.querySelector('[data-child-session-id="mirror"]')).toBeNull();
    const header = screen.getByTestId("subagent-subagents-zone");
    expect(header).toHaveTextContent("Subagents · 2");
    // Launching is excluded from the confirmed-working count.
    expect(header).toHaveTextContent("1 running");
    expect(header).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(header);
    expect(header).toHaveAttribute("aria-expanded", "true");
    expect(childRow(container, "mirror")).toHaveAttribute("data-depth", "1");
    expect(childRow(container, "mirror_launch")).toHaveAttribute("data-depth", "1");
  });

  it("orders the brand icon before the badge before the title, and gives mirrors no badge", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_real: { label: "RA", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    mockChildTree({
      conv_root: [
        childInfo({
          id: "real",
          title: "researcher:auth",
          tool: "researcher",
          session_name: "auth",
          agent_id: "ag_real",
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
        // Mirrors never wear a badge, even when the bound row is configured.
        childInfo({
          id: "mirror",
          title: "Explore:a1",
          tool: "Explore",
          agent_id: "ag_real",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const realRow = childRow(container, "real");
    const icon = realRow.querySelector('[data-harness-icon="claude"]');
    const badge = within(realRow).getByTestId("rail-agent-badge");
    const title = within(realRow).getByText("auth");
    expect(icon).not.toBeNull();
    expect(icon!.compareDocumentPosition(badge) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(badge.compareDocumentPosition(title) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    expandSubagentsZone(container);
    const mirrorRow = childRow(container, "mirror");
    expect(within(mirrorRow).queryByTestId("rail-agent-badge")).toBeNull();
    // Mirrors carry neither the host bar nor its variables.
    expect(mirrorRow.style.boxShadow).toBe("");
    expect(mirrorRow).not.toHaveClass("host-color");
  });

  it("keeps a real child's own mirrors collapsed until expanded without a Subagents zone", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "real", tool: "researcher", session_name: "auth" })],
      real: [
        childInfo({
          id: "nested-mirror",
          title: "Explore:a2",
          tool: "Explore",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    // The root has no mirrors of its own, so no zone header.
    expect(screen.queryByTestId("subagent-subagents-zone")).toBeNull();
    expect(container.querySelector('[data-child-session-id="nested-mirror"]')).toBeNull();
    fireEvent.click(collapseToggleFor(container, "real"));
    const nested = childRow(container, "nested-mirror");
    expect(nested).toHaveAttribute("data-depth", "2");
    expect(within(nested).queryByTestId("rail-agent-badge")).toBeNull();
  });

  it("renders warm/cold pills and zone counts only when warm_state is present", () => {
    mockChildTree({
      conv_parent: [
        childInfo({ id: "w", tool: "researcher", warm_state: "warm" }),
        childInfo({ id: "c", tool: "researcher", warm_state: "cold" }),
        childInfo({ id: "n", tool: "researcher" }),
      ],
    });

    const { container } = renderPanel();

    const warmPill = within(childRow(container, "w")).getByTestId("subagent-warm-state");
    expect(warmPill).toHaveTextContent("Warm");
    expect(warmPill).toHaveClass("bg-warning/15", "text-warning");
    const coldPill = within(childRow(container, "c")).getByTestId("subagent-warm-state");
    expect(coldPill).toHaveTextContent("Cold");
    expect(coldPill).toHaveClass("bg-session-active/15", "text-session-active");
    expect(within(childRow(container, "n")).queryByTestId("subagent-warm-state")).toBeNull();
    expect(screen.getByTestId("subagent-active-zone")).toHaveTextContent("warm 1 · cold 1");
  });

  it("omits the warm/cold counts when no child reports a warm_state", () => {
    mockChildTree({ conv_parent: [childInfo({ id: "n", tool: "researcher" })] });

    renderPanel();

    expect(screen.getByTestId("subagent-active-zone")).not.toHaveTextContent("warm");
  });

  it("shows agent, host, full cwd, branch, preview and task summary in the row tooltip", async () => {
    hostsState.hosts = [{ host_id: "host-1", name: "laptop" }];
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_tip",
          title: "researcher:auth",
          session_name: "auth",
          tool: "researcher",
          host_id: "host-1",
          cwd: "/opt/work/dev/omnigent/fork/rail",
          git_branch: "feature/rail",
          last_message_preview: "Latest preview",
          task_summary: "Investigate auth",
        }),
      ],
    });

    const { container } = renderPanel();

    fireEvent.focus(childRow(container, "conv_tip"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("researcher · laptop");
    expect(tooltip).toHaveTextContent("/opt/work/dev/omnigent/fork/rail");
    expect(tooltip).toHaveTextContent("branch feature/rail");
    expect(tooltip).toHaveTextContent("Latest preview");
    expect(tooltip).toHaveTextContent("Investigate auth");
  });

  it("shows the configured badge on the main row for the root agent", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_root: { label: "RT", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: "claude-native-ui",
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
        items: [
          {
            id: "i1",
            type: "message",
            response_id: "r1",
            status: "completed",
            data: {
              role: "assistant",
              content: [{ type: "output_text", text: "Hello!" }],
            },
          },
        ],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    expect(
      within(screen.getByTestId("subagent-main-row")).getByTestId("rail-agent-badge"),
    ).toHaveTextContent("RT");
    // The badge lives in the title line; the preview aligns with the column
    // structurally rather than through a badge-dependent padding class.
    expect(screen.getByTestId("subagent-main-preview").className).not.toContain("pl-[");
  });

  it("shows the configured badge on a past row", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_past: { label: "PA", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    pastState.children = [
      childInfo({
        id: "past-1",
        title: "researcher:old",
        session_name: "old",
        tool: "researcher",
        agent_id: "ag_past",
        archived: true,
        archived_at: 1_700_000_000,
      }),
    ];

    renderPanel({ rootSessionId: "conv_root" });
    fireEvent.click(screen.getByTestId("subagent-past-zone"));

    expect(
      within(screen.getByTestId("subagent-past-row")).getByTestId("rail-agent-badge"),
    ).toHaveTextContent("PA");
  });

  it("keeps the past zone collapsed until expanded, then pages 20 at a time", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    hostsState.hosts = [{ host_id: "host-1", name: "laptop" }];
    const pastChild = (id: string): ChildSessionInfo =>
      childInfo({
        id,
        title: `researcher:${id}`,
        session_name: id,
        tool: "researcher",
        host_id: "host-1",
        cwd: "/opt/work/dev/omnigent/fork/rail",
        archived: true,
        archived_at: 1_700_000_000,
      });
    let loaded: ChildSessionInfo[] = [];
    pastState.fetchNextPage = vi.fn(() => {
      loaded = Array.from({ length: 25 }, (_, index) => pastChild(`past-${index}`));
      pastState.children = loaded;
      pastState.hasNextPage = false;
    });

    const view = renderPanel({ rootSessionId: "conv_root" });

    // Collapsed and never fetched: no rows and no count.
    expect(screen.queryAllByTestId("subagent-past-row")).toHaveLength(0);
    expect(screen.queryByTestId("subagent-past-load-more")).toBeNull();
    expect(screen.getByTestId("subagent-past-zone")).toHaveTextContent(/^Past$/);

    // The first page lands as the zone expands.
    loaded = Array.from({ length: 20 }, (_, index) => pastChild(`past-${index}`));
    pastState.children = loaded;
    pastState.hasNextPage = true;
    fireEvent.click(screen.getByTestId("subagent-past-zone"));

    expect(screen.getAllByTestId("subagent-past-row")).toHaveLength(20);
    expect(screen.getByTestId("subagent-past-zone")).toHaveTextContent("Past · 20+");
    const firstPastRow = screen.getAllByTestId("subagent-past-row")[0];
    expect(firstPastRow).toHaveTextContent("laptop");
    expect(firstPastRow).toHaveTextContent("/opt/work/dev/omnigent/fork/rail");
    expect(screen.getByTestId("subagent-past-load-more")).toHaveTextContent("Load 20 more");

    fireEvent.click(screen.getByTestId("subagent-past-load-more"));
    expect(pastState.fetchNextPage).toHaveBeenCalled();
    view.rerenderPanel();

    expect(screen.getAllByTestId("subagent-past-row")).toHaveLength(25);
    expect(screen.getByTestId("subagent-past-zone")).toHaveTextContent("Past · 25");
    expect(screen.queryByTestId("subagent-past-load-more")).toBeNull();
  });

  it("shortens the cwd group header but keeps the full path in its title", () => {
    hostsState.hosts = [{ host_id: "host-1", name: "laptop" }];
    const cwd = "/opt/work/omnigent/fork/omnigent-agents-rail";
    mockChildTree({
      conv_parent: [childInfo({ id: "a", tool: "researcher", host_id: "host-1", cwd })],
    });

    renderPanel();

    const header = screen.getByTestId("subagent-cwd-group");
    expect(header).toHaveTextContent(shortenPath(cwd));
    expect(header).toHaveAttribute("title", cwd);
  });

  it("keeps the SDK mark outside the MainRow icon box and yields it to a user badge", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_codex_sdk",
        agentName: "codex-sdk",
        harness: "codex",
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
        kind: "default",
      },
      isLoading: false,
      error: null,
    });

    const first = renderPanel({ rootSessionId: "conv_root" });
    const main = screen.getByTestId("subagent-main-row");
    const box = within(main).getByTestId("subagent-main-harness-icon");
    const mark = within(main).getByTestId("sdk-mark");
    expect(box).not.toContainElement(mark);
    expect(within(main).queryByTestId("rail-agent-badge")).toBeNull();
    first.unmount();

    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_codex_sdk: { label: "XS", borderColor: "#f59e0b", textColor: "theme" } },
      }),
    );
    renderPanel({ rootSessionId: "conv_root" });
    const badgedMain = screen.getByTestId("subagent-main-row");
    expect(within(badgedMain).getByTestId("rail-agent-badge")).toHaveTextContent("XS");
    expect(within(badgedMain).queryByTestId("sdk-mark")).toBeNull();
    expect(within(badgedMain).getByTestId("subagent-main-harness-icon")).not.toContainElement(
      within(badgedMain).getByTestId("rail-agent-badge"),
    );
  });

  it("truncates long archived child titles cleanly in PastChildRow", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    pastState.children = [
      childInfo({
        id: "past-long",
        task_summary: "A very long synthetic archived agent name that must truncate",
      }),
    ];
    renderPanel();
    fireEvent.click(screen.getByTestId("subagent-past-zone"));
    const title = within(screen.getByTestId("subagent-past-row")).getByText(
      "A very long synthetic archived agent name that must truncate",
    );
    expect(title).toHaveClass("min-w-0", "flex-1", "truncate");
    expect(title).not.toHaveClass("shrink-0");
  });
});
