import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useSkills", () => ({
  useSkills: () => ({ skills: [], skillsStatus: "ready", refetch: vi.fn() }),
}));
import type * as UseWorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import type * as UseSessionModule from "@/hooks/useSession";
import type * as UseHostsModule from "@/hooks/useHosts";
import type * as RunnerHealthProviderModule from "@/hooks/RunnerHealthProvider";
import type * as AgentLabelsModule from "@/lib/agentLabels";
import type * as FileViewerContextModule from "@/shell/FileViewerContext";
import type * as UseHarnessInventoryModule from "@/hooks/useHarnessInventory";
import type * as UseSessionLiveMcpServersModule from "@/hooks/useSessionLiveMcpServers";
import type * as UseAgentsModule from "@/hooks/useAgents";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CONTEXT_INDICATOR_STORAGE_KEY } from "@/lib/contextIndicatorPreferences";
import { providerUsageLimitsFromWire } from "@/lib/providerUsageLimits";
import { USAGE_CONTEXT_STORAGE_KEY, usageContextSourceKey } from "@/lib/usageContextPreferences";
import { MobileHeaderButton, MobileHeaderButtonGroup } from "@/shell/MobileHeaderButton";
import {
  MobileHeaderControlsProvider,
  MobileHeaderControlsSlot,
} from "@/shell/MobileHeaderControlsSlot";
import { useChatStore } from "@/store/chatStore";
import * as sessionsApi from "@/lib/sessionsApi";
import { toast } from "sonner";

// Composer reads workspace files via a TanStack query hook (for "@"-file
// mentions); these status-line tests don't exercise it, so stub the hook to
// avoid wrapping every render in a QueryClientProvider.
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => {
  const actual = await importOriginal<typeof UseWorkspaceChangedFilesModule>();
  return {
    ...actual,
    useWorkspaceAllFiles: () => ({ data: undefined }),
    useWorkspaceDirectory: () => ({ data: undefined }),
    useWorkspaceFileSearch: () => ({ data: undefined }),
  };
});
// The "@" menu's session rows read the sidebar cache and a search query; these
// tests don't open it, so stub the source like the workspace hooks above.
vi.mock("@/hooks/useSessionMentionEntries", () => ({
  MENTION_SEARCH_DEBOUNCE_MS: 300,
  useSessionMentionEntries: () => [],
}));

// ComposerStatusLine's PR link reads GitHub info via a TanStack query; stub it
// (default: no PR) so these tests don't need a QueryClientProvider, matching
// the workspace-files stub above.
// The session chips read react-query; their own suites cover them.
vi.mock("@/components/StandingApprovalChip", () => ({
  StandingApprovalChip: () => <span data-testid="standing-approval-chip-stub" />,
}));
vi.mock("@/components/AutoRotationChip", () => ({
  AutoRotationChip: () => <span data-testid="auto-rotation-chip-stub" />,
}));

// Run a workflow lists saved workflows from a TanStack query; none here.
vi.mock("@/hooks/useSavedWorkflows", () => ({
  useSavedWorkflows: () => ({ workflows: [], refresh: () => {} }),
}));
vi.mock("@/hooks/usePullRequests", () => ({
  usePullRequestInfo: () => usePullRequestInfoMock(),
}));
vi.mock("@/shell/FileViewerContext", async (importOriginal) => ({
  ...(await importOriginal<typeof FileViewerContextModule>()),
  useOpenGithubTab: () => openGithubTabMock,
}));

// The archived-comments banner reads session comments via a TanStack query
// hook; stub it so bare Composer renders don't need a QueryClientProvider.
vi.mock("@/hooks/useComments", () => ({ useComments: () => ({ data: [] }) }));

// PR/context/branch now render in the workspace bar via these shared hooks
// (their own component + hook tests cover the variations); stub them so the
// composer renders in isolation with a neutral empty status.
const { useComposerGitStatusMock } = vi.hoisted(() => ({
  useComposerGitStatusMock: vi.fn(),
}));
vi.mock("@/hooks/useComposerGitStatus", () => ({
  useComposerGitStatus: () => useComposerGitStatusMock(),
}));

function composerGitStatus(overrides: Record<string, unknown> = {}) {
  return {
    branch: null,
    branchState: "unknown",
    isWorktree: null,
    worktreePath: null,
    creationBranch: null,
    repoNameWithOwner: "omnigent-ai/omnigent",
    githubState: "ready",
    prCount: 0,
    prNumber: null,
    refresh: () => {},
    refreshing: false,
    ...overrides,
  };
}
vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: () => ({ children: [] }),
}));
vi.mock("@/hooks/useHarnessInventory", async (importOriginal) => ({
  ...(await importOriginal<typeof UseHarnessInventoryModule>()),
  useHostMcpServers: () => ({ data: [], isLoading: false, isError: false }),
}));
vi.mock("@/hooks/useSessionLiveMcpServers", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionLiveMcpServersModule>()),
  useSessionLiveMcpServers: () => ({ data: undefined, isError: false }),
  useReconnectLiveMcpServer: () => ({
    reconnect: () => {},
    reconnectingName: null,
    error: null,
    clearError: () => {},
  }),
}));
// /mcp reads the session's agent via a TanStack query; stub it (no agent loaded)
// so these renders don't need a QueryClientProvider either.
vi.mock("@/hooks/useAgents", async (importOriginal) => ({
  ...(await importOriginal<typeof UseAgentsModule>()),
  useSessionAgent: () => ({ data: undefined, isError: false }),
}));
vi.mock("@/lib/agentControlsApi", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useAgentControls: vi.fn(() => ({ data: undefined, isLoading: false, isError: false })),
}));

// HostBadge now lives in the status-line tray (left of the worktree branch).
// It reads the session's host binding via these hooks; stub them so the badge
// renders deterministically without a QueryClient / RunnerHealth provider. The
// default is "not host-bound", so the badge self-hides and the existing branch/
// ring/harness assertions are unchanged; host-aware tests override per case.
const {
  useSessionMock,
  useHostsMock,
  useCodexRateLimitsMock,
  useSessionHostOnlineMock,
  usePullRequestInfoMock,
  openGithubTabMock,
} = vi.hoisted(() => ({
  useSessionMock: vi.fn(),
  useHostsMock: vi.fn(),
  useCodexRateLimitsMock: vi.fn(),
  useSessionHostOnlineMock: vi.fn(),
  usePullRequestInfoMock: vi.fn(),
  openGithubTabMock: vi.fn(),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionModule>()),
  useSession: (id: string | null | undefined) => useSessionMock(id),
}));
vi.mock("@/hooks/useHosts", async (importOriginal) => ({
  ...(await importOriginal<typeof UseHostsModule>()),
  useHosts: (opts: unknown) => useHostsMock(opts),
  useCodexRateLimits: (hostId: string | null, enabled: boolean, options?: unknown) =>
    useCodexRateLimitsMock(hostId, enabled, options),
}));
vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof RunnerHealthProviderModule>()),
  useSessionHostOnline: (id: string | undefined) => useSessionHostOnlineMock(id),
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabelsModule>()),
  useBrainHarnessLabels: () => ({
    "claude-sdk": "Claude SDK",
    codex: "Codex",
    cursor: "Cursor",
    pi: "Pi",
    antigravity: "Antigravity",
    copilot: "Copilot",
  }),
  useFileMentionHarnesses: () => new Set<string>(),
}));

import { BRAIN_HARNESS_LABELS } from "@/lib/agentLabels";
import {
  Composer,
  composerHarnessLabel,
  formatCodexRateLimits,
  formatModelEffortStatusLabel,
} from "./ChatPage";

// Pins the visibility rules for the status-line tray under the composer:
// it shows the worktree branch (truncated so the tray never wraps), current
// model/effort, and the context ring. It must not render at all when none
// has data — no dead shelf attached to the composer. Session cost was moved
// OUT of this tray into the header agent-info popover, so a priced cost must
// NOT resurrect the tray or appear here.

/** Minimal ComposerProps for an interactive (writable, idle) composer. */
function composerProps(overrides: Partial<Parameters<typeof Composer>[0]> = {}) {
  return {
    status: "idle" as const,
    isWorking: false,
    disabled: false,
    onSend: vi.fn(),
    onNewSession: vi.fn(),
    onStop: vi.fn(),
    agents: undefined,
    selectedAgentId: null,
    permissionLevel: null,
    readOnlyReason: null,
    replyQuotes: [],
    onRemoveQuote: vi.fn(),
    onClearAllQuotes: vi.fn(),
    effortLevels: ["low", "medium", "high"] as const,
    showEffort: true,
    showModels: false,
    modelPickerKind: null,
    codexModelOptions: [],
    showCodexPlanMode: false,
    ...overrides,
  };
}

function renderComposer(overrides: Partial<Parameters<typeof Composer>[0]> = {}) {
  return render(
    <MemoryRouter initialEntries={["/c/session-line"]}>
      <TooltipProvider>
        <Composer {...composerProps(overrides)} />
      </TooltipProvider>
    </MemoryRouter>,
  );
}

/** The status-line tray — absent when no branch / ring has data. */
function statusLine(): Element | null {
  return document.querySelector('[data-testid="composer-status-line"]');
}

/** Bind the active session to an online host named `name` so HostBadge shows. */
function bindHost(name: string) {
  useSessionMock.mockReturnValue({
    session: { hostId: "host_a1b2" },
    isLoading: false,
    error: null,
  });
  useHostsMock.mockReturnValue({
    data: [
      { host_id: "host_a1b2", name, owner: "alice", status: "online", sandbox_provider: null },
    ],
  });
  useSessionHostOnlineMock.mockReturnValue(true);
}

describe("Composer status line (branch + context ring)", () => {
  beforeEach(() => {
    localStorage.removeItem(CONTEXT_INDICATOR_STORAGE_KEY);
    localStorage.removeItem(USAGE_CONTEXT_STORAGE_KEY);
    useComposerGitStatusMock.mockReset().mockReturnValue(composerGitStatus());
    // Default: no host bound, so HostBadge renders nothing.
    useSessionMock.mockReset().mockReturnValue({
      session: { hostId: null },
      isLoading: false,
      error: null,
    });
    useHostsMock.mockReset().mockReturnValue({ data: [] });
    useCodexRateLimitsMock.mockReset().mockReturnValue({ data: null });
    useSessionHostOnlineMock.mockReset().mockReturnValue(undefined);
    usePullRequestInfoMock.mockReset().mockReturnValue({ data: undefined });
    useComposerGitStatusMock.mockReset().mockReturnValue(composerGitStatus());
    openGithubTabMock.mockReset();
    useChatStore.setState({
      conversationId: "conv_test",
      contextWindow: null,
      autoCompactTokenLimit: null,
      providerUsageLimits: null,
      reportedContextReading: null,
      tokensUsed: null,
      sessionCostUsd: null,
      gitBranch: null,
      llmModel: null,
      sessionModelOverride: null,
      sessionReasoningEffort: null,
      codexModelOptions: [],
      codexPlanMode: false,
      nativeVendorOwnsModel: false,
      sessionHarness: null,
      boundAgentName: null,
      subAgentName: null,
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it.each([
    ["ask", "Ask every time"],
    ["plan", "Plan"],
    ["accept-edits", "Accept edits"],
    ["auto", "Auto"],
    ["full", "Full access"],
  ])("allows switching from Antigravity tier %s without managed-tier state", (tier, label) => {
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_test",
        status: "idle",
        permissionTierState: null,
        labels: {
          "omnigent.wrapper": "antigravity-native-ui",
          "omnigent.antigravity_native.permission_tier": tier,
        },
      },
      isLoading: false,
      error: null,
    });
    useChatStore.setState({ sessionHarness: "antigravity-native" });
    renderComposer({ modelPickerKind: "antigravity", showClaudePermissionMode: true });
    const picker = screen.getByRole("button", { name: `Permission mode: ${label}` });
    expect(picker).toBeEnabled();
    fireEvent.pointerDown(picker, { button: 0 });
    for (const option of ["ask", "plan", "accept-edits", "auto", "full"]) {
      const item = screen.getByTestId(`composer-permission-option-${option}`);
      expect(item).toBeVisible();
      expect(item).not.toHaveAttribute("data-disabled");
    }
  });

  it("shows a refused Antigravity permission change and keeps the confirmed tier", async () => {
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_test",
        status: "idle",
        permissionTierState: null,
        labels: {
          "omnigent.wrapper": "antigravity-native-ui",
          "omnigent.antigravity_native.permission_tier": "ask",
        },
      },
      isLoading: false,
      error: null,
    });
    useChatStore.setState({ sessionHarness: "antigravity-native" });
    const patch = vi
      .spyOn(sessionsApi, "updateSession")
      .mockRejectedValueOnce(new Error("Runner is busy"));
    renderComposer({ modelPickerKind: "antigravity", showClaudePermissionMode: true });
    fireEvent.pointerDown(screen.getByTestId("composer-permission-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("composer-permission-option-auto"));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith("conv_test", {
        claudePermissionMode: "auto",
      }),
    );
    expect(await screen.findByText("Runner is busy")).toBeVisible();
    expect(screen.getByTestId("composer-permission-chip")).toHaveAccessibleName(
      "Permission mode: Ask every time",
    );
  });

  it("sends a combined model and effort change and re-reads on refusal", async () => {
    const models = [{ id: "gpt-oss", displayName: "GPT OSS", efforts: ["medium"] }];
    useSessionMock.mockReturnValue({
      session: { id: "conv_test", labels: { "omnigent.wrapper": "antigravity-native-ui" } },
      isLoading: false,
      error: null,
    });
    const refresh = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      sessionHarness: "antigravity-native",
      sessionModelOverride: "claude-sonnet-5-5",
      sessionReasoningEffort: "high",
      refreshSessionState: refresh,
    });
    const patch = vi
      .spyOn(sessionsApi, "updateSession")
      .mockRejectedValueOnce(new Error("Model switch refused"));
    vi.spyOn(sessionsApi, "refreshSessionModelOptions").mockResolvedValue(models);
    const failure = vi.spyOn(toast, "error");
    renderComposer({ modelPickerKind: "antigravity", showModels: true, codexModelOptions: models });
    fireEvent.pointerDown(screen.getByTestId("composer-config-gear"), { button: 0 });
    fireEvent.click(screen.getByTestId("composer-agent-edit"));
    fireEvent.click(screen.getByTestId("composer-agent-model-gpt-oss"));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith("conv_test", {
        modelOverride: "gpt-oss",
        reasoningEffort: null,
      }),
    );
    await waitFor(() => expect(refresh).toHaveBeenCalledWith("conv_test"));
    await waitFor(() => expect(failure).toHaveBeenCalledWith("Model switch refused"));
    expect(useChatStore.getState().sessionModelOverride).toBe("claude-sonnet-5-5");
    expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
  });

  it("never renders the session cost in the status line", () => {
    // Cost moved to the agent-info popover. A priced cost here would mean
    // the move regressed and the cost is being shown in two places.
    useChatStore.setState({ contextWindow: 100_000, tokensUsed: 25_000, sessionCostUsd: 1.23 });
    renderComposer();
    expect(screen.queryByText(/session cost/i)).toBeNull();
    expect(screen.queryByText("$1.23")).toBeNull();
  });

  it("omits the tray when neither branch nor ring is visible", () => {
    // No branch, no context info — and a priced cost must not resurrect
    // the tray now that cost lives elsewhere.
    useChatStore.setState({ sessionCostUsd: 0.5 });
    renderComposer();
    expect(statusLine()).toBeNull();
  });

  it("shows the context ring with the correct used percentage", () => {
    useChatStore.setState({ contextWindow: 100_000, tokensUsed: 25_000 });
    renderComposer();
    expect(statusLine()).toBeNull();
    // 25k of 100k → 25% used; a wrong value means the ring wired the
    // wrong store fields through its props.
    expect(screen.getByLabelText("25% of context used")).toBeInTheDocument();
  });

  it("shows progress to the host model's compact point when the replacement is enabled", () => {
    localStorage.setItem(CONTEXT_INDICATOR_STORAGE_KEY, "compact");
    useChatStore.setState({
      contextWindow: 100_000,
      autoCompactTokenLimit: 80_000,
      tokensUsed: 20_000,
    });

    renderComposer();

    const trigger = screen.getByLabelText("25% of compact budget used");
    expect(trigger).toBeInTheDocument();
    expect(trigger).not.toHaveTextContent("25%");
    expect(trigger).not.toHaveTextContent("20k/80k");
    expect(screen.queryByLabelText(/of context used/)).toBeNull();
  });

  it("uses the selected manual percentage for the compact ring", () => {
    localStorage.setItem(CONTEXT_INDICATOR_STORAGE_KEY, "compact");
    const sourceKey = usageContextSourceKey({
      hostId: "",
      agentName: "polly",
      harness: "pi",
      model: "model-a",
    });
    localStorage.setItem(
      USAGE_CONTEXT_STORAGE_KEY,
      JSON.stringify({
        version: 5,
        showProviderUsageLimits: true,
        overrides: {
          [sourceKey]: {
            contextWindowTokens: 100_000,
            autoCompactBufferTokens: 50_000,
            autoCompactBufferPercent: 20,
            compactBufferMode: "percent",
          },
        },
        lastProviderUsageLimits: {},
      }),
    );
    useChatStore.setState({
      contextWindow: 100_000,
      autoCompactTokenLimit: 70_000,
      tokensUsed: 20_000,
      boundAgentName: "polly",
      sessionHarness: "pi",
      llmModel: "model-a",
    });
    renderComposer();
    expect(screen.getByLabelText("25% of compact budget used")).toBeInTheDocument();
  });

  it("shows the compact budget with upstream's compact tooltip layout", async () => {
    localStorage.setItem(CONTEXT_INDICATOR_STORAGE_KEY, "compact");
    useChatStore.setState({
      contextWindow: 100_000,
      autoCompactTokenLimit: 80_000,
      tokensUsed: 20_000,
    });
    renderComposer();

    const trigger = screen.getByLabelText("25% of compact budget used");
    await userEvent.setup().hover(trigger);

    await waitFor(() => expect(screen.getByText("20K / 80K tokens")).toBeInTheDocument());
    expect(screen.queryByText("20,000 / 80,000 tokens · 25%")).toBeNull();
    expect(screen.queryByText(/to Compact/i)).toBeNull();
  });

  it("falls back to context usage when the host cannot report a compact point", () => {
    localStorage.setItem(CONTEXT_INDICATOR_STORAGE_KEY, "compact");
    useChatStore.setState({
      contextWindow: 100_000,
      autoCompactTokenLimit: null,
      tokensUsed: 20_000,
    });

    renderComposer();

    expect(screen.getByLabelText("20% of context used")).toBeInTheDocument();
  });

  it("no longer renders the harness label in the status tray (moved to the config gear)", () => {
    // The harness identity moved from the tray into the config gear's hover
    // tooltip, so it must never resurface in the status line — for a native
    // vendor session or an SDK/bundle session.
    useChatStore.setState({ contextWindow: 100_000, tokensUsed: 25_000, sessionHarness: "pi" });
    renderComposer({
      modelPickerKind: "codex",
      agents: [{ id: "a1", name: "polly" }],
      selectedAgentId: "a1",
    });

    expect(screen.queryByTestId("composer-harness")).toBeNull();
  });

  it("no longer renders model/effort in the status tray (moved to the composer label)", () => {
    // The swap moved the model/effort label out of the tray and into the
    // composer's read-only label, so it must never resurface here — even for a
    // vendor-owned native session where the model used to be (wrongly) shown.
    useChatStore.setState({
      llmModel: "claude-sonnet-4-6",
      sessionReasoningEffort: "medium",
      nativeVendorOwnsModel: true,
      contextWindow: 100_000,
      tokensUsed: 25_000,
    });
    renderComposer();

    expect(screen.queryByTestId("composer-model-effort")).toBeNull();
  });

  it("draws the ring arc as what's used, not what's left", () => {
    // 25k of 100k → the visible arc must encode the 25% USED, so the
    // ring starts empty and fills as context is consumed. If the arc
    // encoded the 75% remaining instead, a fresh session would show a
    // full ring — the confusing state this guards against.
    useChatStore.setState({ contextWindow: 100_000, tokensUsed: 25_000 });
    renderComposer();
    const ring = screen.getByLabelText("25% of context used");
    // The track is the first circle; the second is the used arc.
    const arc = ring.querySelectorAll("circle")[1];
    const circumference = 2 * Math.PI * 5.5;
    const dash = arc.getAttribute("stroke-dasharray") ?? "";
    const drawn = Number.parseFloat(dash.split(" ")[0]);
    expect(drawn).toBeCloseTo(0.25 * circumference, 3);
    // Belt and suspenders: it must NOT be the 75%-remaining arc.
    expect(drawn).not.toBeCloseTo(0.75 * circumference, 3);
  });

  it("renders no arc circle at 0% used", () => {
    // A zero-length dash with round linecaps still paints the caps — a
    // phantom dot at 12 o'clock suggesting usage on a fresh session.
    // Only the track circle may render.
    useChatStore.setState({ contextWindow: 100_000, tokensUsed: 0 });
    renderComposer();
    const ring = screen.getByLabelText("0% of context used");
    expect(ring.querySelectorAll("circle")).toHaveLength(1);
  });

  it("hides the ring on a zero context window instead of rendering NaN", () => {
    // The SSE usage path rejects context_window <= 0 but the session
    // snapshot path passes it through; 0/0 would render "NaN%".
    useChatStore.setState({ contextWindow: 0, tokensUsed: 0 });
    renderComposer();
    expect(statusLine()).toBeNull();
    expect(screen.queryByLabelText(/context used/)).toBeNull();
  });

  // The worktree branch (live text, truncation, honest placeholder) moved into
  // the shared ComposerWorkspaceStatus, fed by useComposerGitStatus's
  // host-derived branch state — covered by ComposerWorkspaceStatus.test +
  // useComposerGitStatus.test. The composer parity test asserts the bar still
  // renders the shared branch control.

  it("shows a persistent Plan mode badge when Codex Plan mode is active", () => {
    useChatStore.setState({ codexPlanMode: true });
    renderComposer();

    expect(statusLine()).not.toBeNull();
    expect(screen.getByTestId("composer-plan-mode")).toHaveTextContent("Plan mode");
  });

  it("records observed Codex context for Settings without caching quota", () => {
    bindHost("host-alpha");
    useChatStore.setState({
      boundAgentName: "codex",
      sessionHarness: "codex-native",
      llmModel: "cxrouter/model-m1",
      reportedContextReading: {
        model: "cxrouter/model-m1",
        contextWindow: 123456,
        autoCompactTokenLimit: null,
      },
    });
    renderComposer({
      modelPickerKind: "codex",
      codexRateLimits: {
        session_provider: "alpha",
        captured_at: Math.floor(Date.now() / 1000),
        limits: [],
      },
    });
    const key = usageContextSourceKey({
      hostId: "host_a1b2",
      agentName: "codex",
      harness: "codex-native",
      model: "cxrouter/model-m1",
    });
    const saved = JSON.parse(localStorage.getItem(USAGE_CONTEXT_STORAGE_KEY) ?? "{}");
    expect(saved.reportedContext?.[key]?.contextWindow).toBe(123456);
    expect(Object.keys(saved.lastProviderUsageLimits ?? {})).toHaveLength(0);
  });

  it("expires AG windows at reset and receipt deadlines on an idle connection", () => {
    vi.useFakeTimers();
    try {
      const now = Math.floor(Date.now() / 1000);
      vi.setSystemTime(now * 1000);
      useChatStore.setState({
        boundAgentName: "orch",
        sessionHarness: "ag-acp",
        providerUsageLimits: {
          provider: "Antigravity",
          capturedAt: now,
          windows: [
            { label: "5h", ariaLabel: "five hours", usedPercent: 12, resetsAt: now + 1 },
            { label: "w", ariaLabel: "weekly", usedPercent: 34, freshUntil: now + 2 },
          ],
        },
      });
      renderComposer();
      expect(screen.getByTestId("composer-provider-usage-limits")).toHaveTextContent(
        "5h:12% w:34%",
      );
      act(() => {
        vi.advanceTimersByTime(1010);
      });
      expect(screen.getByTestId("composer-provider-usage-limits").textContent).toBe("w:34%");
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps Plan mode in the tray and the single context ring in the workspace bar", () => {
    useChatStore.setState({ codexPlanMode: true, contextWindow: 100_000, tokensUsed: 25_000 });
    renderComposer({ modelPickerKind: "codex" });

    const plan = screen.getByTestId("composer-plan-mode");
    const ring = screen.getByLabelText("25% of context used");
    expect(ring).not.toHaveTextContent("25%");
    expect(ring).not.toHaveTextContent("25k/100k");
    expect(plan.closest('[data-testid="composer-status-line"]')).not.toBeNull();
    expect(ring.closest('[data-testid="composer-workspace-controls"]')).not.toBeNull();
    expect(screen.getAllByTestId("composer-context-ring")).toHaveLength(1);
  });

  it("keeps Codex quota usage in the tray beside the workspace context controls", () => {
    bindHost("mac-laptop");
    const codexRateLimits: NonNullable<Parameters<typeof Composer>[0]["codexRateLimits"]> = {
      captured_at: Math.floor(Date.now() / 1000),
      limits: [
        {
          limit_id: "codex",
          windows: [
            { kind: "primary", used_percent: 11, window_duration_mins: 300 },
            { kind: "secondary", used_percent: 6, window_duration_mins: 10_080 },
          ],
        },
      ],
    };
    useChatStore.setState({
      sessionHarness: "codex-native",
      llmModel: "gpt-5.6-sol",
      contextWindow: 100_000,
      tokensUsed: 25_000,
    });

    renderComposer({ codexRateLimits });

    const quota = screen.getByTestId("composer-provider-usage-limits");
    const ring = screen.getByLabelText("25% of context used");
    expect(quota).toHaveTextContent("5h:11% w:6%");
    expect(quota).not.toHaveTextContent("m:");
    expect(quota.closest('[data-testid="composer-status-line"]')).not.toBeNull();
    expect(ring.closest('[data-testid="composer-workspace-controls"]')).not.toBeNull();
  });

  it.each([true, false])(
    "tightens status-line and form bottom padding only on mobile while the keyboard is open (mobile=%s)",
    (mobile) => {
      const mediaQuery = window.matchMedia("(max-width: 1180.98px)");
      vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
        ...mediaQuery,
        media: query,
        matches: mobile && query === "(max-width: 1180.98px)",
      }));
      const viewport = Object.assign(new EventTarget(), { height: 844, offsetTop: 0 });
      vi.stubGlobal("innerHeight", 844);
      vi.stubGlobal("visualViewport", viewport);
      try {
        const codexRateLimits: NonNullable<Parameters<typeof Composer>[0]["codexRateLimits"]> = {
          captured_at: Math.floor(Date.now() / 1000),
          limits: [
            {
              limit_id: "codex",
              windows: [{ kind: "secondary", used_percent: 69, window_duration_mins: 10_080 }],
            },
          ],
        };
        useChatStore.setState({
          sessionHarness: "codex-native",
          llmModel: "gpt-5.6-sol",
        });

        const { container } = renderComposer({ codexRateLimits });
        const form = container.querySelector("form.chat-composer-form");
        const tray = statusLine();
        const quota = screen.getByTestId("composer-provider-usage-limits");
        expect(quota).toHaveTextContent("w:69%");
        expect(form).not.toHaveAttribute("data-keyboard-open");
        expect(tray).toHaveClass("pb-1.5");
        expect(tray).not.toHaveClass("pb-0");
        if (mobile) {
          expect(form).toHaveClass("pb-[max(16px,env(safe-area-inset-bottom))]");
        } else {
          expect(form).toHaveClass("pb-[max(20px,env(safe-area-inset-bottom))]");
        }

        act(() => {
          viewport.height = 542;
          viewport.dispatchEvent(new Event("resize"));
        });

        expect(quota.closest('[data-testid="composer-status-line"]')).toBe(tray);
        if (mobile) {
          expect(form).toHaveAttribute("data-keyboard-open", "true");
          expect(form).toHaveClass("pb-1");
          expect(form).not.toHaveClass("pb-[max(16px,env(safe-area-inset-bottom))]");
          expect(tray).toHaveClass("pb-0");
          expect(tray).not.toHaveClass("pb-1.5");
        } else {
          expect(form).not.toHaveAttribute("data-keyboard-open");
          expect(form).toHaveClass("pb-[max(20px,env(safe-area-inset-bottom))]");
          expect(tray).toHaveClass("pb-1.5");
        }

        act(() => {
          viewport.height = 844;
          viewport.dispatchEvent(new Event("resize"));
        });

        expect(form).not.toHaveAttribute("data-keyboard-open");
        expect(tray).toHaveClass("pb-1.5");
        expect(tray).not.toHaveClass("pb-0");
      } finally {
        vi.unstubAllGlobals();
      }
    },
  );

  it("keeps the last Codex reading when the Host has no fresh measurement", () => {
    bindHost("windows-pc");
    const sourceKey = usageContextSourceKey({
      hostId: "host_a1b2",
      agentName: "codex",
      harness: "codex",
      model: "gpt-5.6-sol",
    });
    localStorage.setItem(
      USAGE_CONTEXT_STORAGE_KEY,
      JSON.stringify({
        version: 4,
        showProviderUsageLimits: true,
        overrides: {},
        lastProviderUsageLimits: {
          [sourceKey]: {
            provider: "Codex",
            scope: "Codex",
            capturedAt: Math.floor(Date.now() / 1000),
            windows: [{ label: "5h", ariaLabel: "5 hour", usedPercent: 13 }],
          },
        },
      }),
    );
    useChatStore.setState({
      boundAgentName: "codex",
      sessionHarness: "codex",
      llmModel: "gpt-5.6-sol",
    });

    renderComposer({ modelPickerKind: "codex", codexRateLimits: null });

    expect(screen.getByTestId("composer-provider-usage-limits")).toHaveTextContent("5h:13%");
  });

  it("does not reuse a Claude reading for a Codex source", () => {
    bindHost("shared-host");
    const sourceKey = usageContextSourceKey({
      hostId: "host_a1b2",
      agentName: "codex",
      harness: "codex",
      model: "gpt-5.6-sol",
    });
    localStorage.setItem(
      USAGE_CONTEXT_STORAGE_KEY,
      JSON.stringify({
        version: 4,
        showProviderUsageLimits: true,
        overrides: {},
        lastProviderUsageLimits: {
          [sourceKey]: {
            provider: "Claude",
            capturedAt: 1_900_000_000,
            windows: [{ label: "5h", ariaLabel: "5 hour", usedPercent: 77 }],
          },
        },
      }),
    );
    useChatStore.setState({
      boundAgentName: "codex",
      sessionHarness: "codex",
      llmModel: "gpt-5.6-sol",
    });

    renderComposer({ modelPickerKind: "codex", codexRateLimits: null });

    expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();
  });

  it("shows Claude plan windows from the session harness adapter", () => {
    useChatStore.setState({
      sessionHarness: "claude-native",
      contextWindow: 200_000,
      tokensUsed: 50_000,
      providerUsageLimits: {
        provider: "Claude",
        scope: "Claude plan",
        capturedAt: Math.floor(Date.now() / 1000),
        windows: [
          { label: "5h", ariaLabel: "5 hour", usedPercent: 21 },
          { label: "w", ariaLabel: "weekly", usedPercent: 9 },
        ],
      },
    });

    renderComposer({ modelPickerKind: "claude" });

    expect(screen.getByTestId("composer-provider-usage-limits")).toHaveTextContent("5h:21% w:9%");
  });

  it("shows route pool limits for a routed Codex session and never falls back to official cache", () => {
    bindHost("workstation");
    const sourceKey = usageContextSourceKey({
      hostId: "host_a1b2",
      agentName: "codex",
      harness: "codex-native",
      model: "route-b/model-x",
    });
    localStorage.setItem(
      USAGE_CONTEXT_STORAGE_KEY,
      JSON.stringify({
        version: 4,
        showProviderUsageLimits: true,
        overrides: {},
        lastProviderUsageLimits: {
          [sourceKey]: {
            provider: "Codex",
            scope: "Codex",
            capturedAt: Math.floor(Date.now() / 1000),
            windows: [{ label: "w", ariaLabel: "weekly", usedPercent: 98 }],
          },
        },
      }),
    );
    useChatStore.setState({
      boundAgentName: "codex",
      sessionHarness: "codex-native",
      llmModel: "route-b/model-x",
    });

    // A pool name alone cannot identify its current member.
    const rerenderComposer = (
      rerender: ReturnType<typeof render>["rerender"],
      overrides: Partial<Parameters<typeof Composer>[0]>,
    ) =>
      rerender(
        <MemoryRouter initialEntries={["/c/session-line"]}>
          <TooltipProvider>
            <Composer {...composerProps(overrides)} />
          </TooltipProvider>
        </MemoryRouter>,
      );

    localStorage.setItem(
      USAGE_CONTEXT_STORAGE_KEY,
      JSON.stringify({
        version: 6,
        showProviderUsageLimits: true,
        overrides: {},
        lastProviderUsageLimits: {
          [sourceKey]: {
            provider: "Codex",
            scope: "Codex",
            pool: "pool-a",
            capturedAt: Math.floor(Date.now() / 1000),
            windows: [{ label: "w", ariaLabel: "weekly", usedPercent: 98 }],
          },
        },
      }),
    );

    // 1. Pending (pool unresolved): official pool-a cache must not flash.
    const { rerender } = renderComposer({
      modelPickerKind: "codex",
      codexRateLimits: null,
    });
    expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();

    // 2. Resolved pool-b with no reading: stale pool-a cache must not appear.
    rerenderComposer(rerender, {
      modelPickerKind: "codex",
      codexRateLimits: {
        captured_at: 0,
        limits: [],
        pool: "pool-b",
        provider_usage_limits: null,
      },
    });
    expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();

    // 3. Resolved pool-b with fresh reading: displays pool-b and persists under pool-b key.
    rerenderComposer(rerender, {
      modelPickerKind: "codex",
      codexRateLimits: {
        captured_at: Math.floor(Date.now() / 1000),
        limits: [],
        pool: "pool-b",
        provider_usage_limits: {
          provider: "Codex",
          scope: "Pool B",
          pool: "pool-b",
          capturedAt: Math.floor(Date.now() / 1000),
          windows: [
            { label: "5h", ariaLabel: "5 hour", usedPercent: 14 },
            { label: "w", ariaLabel: "weekly", usedPercent: 27 },
          ],
        },
      },
    });
    const quota = screen.getByTestId("composer-provider-usage-limits");
    expect(quota).toHaveTextContent("5h:14% w:27%");
    expect(quota).toHaveAttribute(
      "aria-label",
      "Codex Pool B usage: 5 hour 14% used, weekly 27% used",
    );

    // 4. Live transition to unmapped pool drops pool-b immediately.
    rerenderComposer(rerender, {
      modelPickerKind: "codex",
      codexRateLimits: {
        captured_at: 0,
        limits: [],
        pool: null,
        provider_usage_limits: null,
      },
    });
    expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();

    // 5. Returning to pool-b without a reading cannot reuse the previous member.
    rerenderComposer(rerender, {
      modelPickerKind: "codex",
      codexRateLimits: {
        captured_at: 0,
        limits: [],
        pool: "pool-b",
        provider_usage_limits: null,
      },
    });
    expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();

    // 6. A pre-upgrade entry is no proof of the current member either.
    rerenderComposer(rerender, {
      modelPickerKind: "codex",
      codexRateLimits: {
        captured_at: 0,
        limits: [],
        pool: "pool-a",
        provider_usage_limits: null,
      },
    });
    expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();
  });

  it.each([25, 51, 53])(
    "follows official pool switches through a native reading at +%i",
    async (offset) => {
      bindHost("workstation");
      useChatStore.setState({
        boundAgentName: "codex",
        sessionHarness: "codex-native",
        llmModel: "model",
      });
      const { useCodexRateLimits } =
        await vi.importActual<typeof UseHostsModule>("@/hooks/useHosts");
      const client = new QueryClient();
      const { result } = renderHook(
        () => useCodexRateLimits("host_a1b2", false, { sessionId: "conv_test", model: "model" }),
        {
          wrapper: ({ children }) => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
          ),
        },
      );
      const fetch = vi.spyOn(globalThis, "fetch");
      const now = Math.floor(Date.now() / 1000) - 60;
      const read = async (sample: number | null, payload: object) => {
        fetch.mockResolvedValueOnce(
          Response.json({
            pool: "router",
            ...(sample === null
              ? {}
              : { group_observed_at: now + 50, group_snapshot_at: now + sample }),
            ...payload,
          }),
        );
        const { data } = await result.current.refetch({ throwOnError: true });
        return (
          <MemoryRouter>
            <TooltipProvider>
              <Composer {...composerProps({ modelPickerKind: "codex", codexRateLimits: data })} />
            </TooltipProvider>
          </MemoryRouter>
        );
      };
      const member = (captured: number, used: number) => ({
        provider_usage_limits: {
          provider: "Codex",
          captured_at: now + captured,
          windows: [{ label: "w", aria_label: "weekly", used_percent: used }],
        },
      });
      const nativeReading = (captured: number, used: number) => ({
        rate_limits: {
          captured_at: now + captured,
          limits: [
            {
              limit_id: "codex",
              windows: [{ kind: "primary", used_percent: used, window_duration_mins: 300 }],
            },
          ],
        },
      });
      // A native reading may already be cached before the group was first reported.
      const first =
        offset === 53 ? await read(null, nativeReading(51, 70)) : await read(52, member(0, 70));
      const native = await read(53, nativeReading(offset, 20));
      const latest = await read(55, member(54, 35));
      const clear = await read(56, {});
      const value = () => screen.queryByTestId("composer-provider-usage-limits")?.textContent;
      const { rerender } = render(first);
      expect(value()).toBe(offset === 53 ? "5h:70%" : "w:70%");
      rerender(native);
      expect(value()).toBe("5h:20%");
      rerender(first);
      expect(value()).toBe("5h:20%");
      rerender(latest);
      expect(value()).toBe("w:35%");
      rerender(native);
      expect(value()).toBe("w:35%");
      rerender(clear);
      expect(value()).toBeUndefined();
      rerender(first);
      expect(value()).toBeUndefined();
      rerender(native);
      expect(value()).toBeUndefined();
    },
  );

  it("orders same-pool readings, clears unknown members and isolates inherited hosts", () => {
    useChatStore.setState({
      boundAgentName: "codex",
      sessionHarness: "codex-native",
      llmModel: "r/model",
    });
    const now = Math.floor(Date.now() / 1000);
    const frame = (host: string, offset: number, used: number | null) => {
      useSessionMock.mockReturnValue({ session: { effectiveHostId: host } });
      const capturedAt = now + offset;
      const codexRateLimits = {
        pool: "router",
        limits: [],
        captured_at: used === null ? 0 : capturedAt,
        provider_usage_limits:
          used === null
            ? null
            : {
                provider: "Codex",
                pool: "router",
                capturedAt,
                windows: [{ label: "5h", ariaLabel: "5 hour", usedPercent: used }],
              },
      };
      return (
        <MemoryRouter>
          <TooltipProvider>
            <Composer {...composerProps({ modelPickerKind: "codex", codexRateLimits })} />
          </TooltipProvider>
        </MemoryRouter>
      );
    };
    const value = () => screen.queryByTestId("composer-provider-usage-limits")?.textContent;
    const { rerender } = render(frame("host-a", -3, 70));
    expect(value()).toBe("5h:70%");
    rerender(frame("host-a", -3, 20));
    expect(value()).toBe("5h:20%");
    rerender(frame("host-a", -2, 70));
    rerender(frame("host-a", -3, 20));
    expect(value()).toBe("5h:70%");
    rerender(frame("host-a", -1, null));
    expect(value()).toBeUndefined();
    rerender(frame("host-b", -3, 0));
    expect(value()).toBe("5h:0%");
    rerender(frame("host-a", -3, 20));
    expect(value()).toBeUndefined();
    rerender(frame("host-a", 0, 100));
    expect(value()).toBe("5h:100%");
  });

  it("keeps a bound host visible in the shared toolbar without an empty footer", () => {
    // Regression: removing the harness label from the tray must not take the
    // host badge + context footer with it. A host-bound session (e.g. a codex
    // session with no worktree branch, before the ring populates) still shows
    // the tray so the host indicator is visible.
    bindHost("mac-laptop");
    useChatStore.setState({ gitBranch: null, contextWindow: null, tokensUsed: null });
    renderComposer();

    expect(statusLine()).toBeNull();
    expect(screen.getByTestId("composer-host-select")).toHaveAccessibleName(
      "Host mac-laptop, online",
    );
  });

  it("places the host in the action row below the shared workspace bar", () => {
    // The host indicator moved out of the chat header into this tray; it
    // sits immediately left of the worktree branch.
    bindHost("mac-laptop");
    useComposerGitStatusMock.mockReturnValue(
      composerGitStatus({
        branch: "geist",
        branchState: "ready",
        isWorktree: true,
        worktreePath: "/workspace/geist",
      }),
    );
    renderComposer();

    const host = screen.getByTestId("composer-host-select");
    const branch = screen.getByTestId("composer-git-branch");
    expect(host).toHaveAccessibleName("Host mac-laptop, online");
    expect(branch.compareDocumentPosition(host) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
  });

  it("keeps reconnect help available from the shared host menu", () => {
    // An offline host surfaces the reconnect affordance in the host badge (in
    // place of the old banner below the composer) while keeping the host name:
    // the tray shows even with no branch/ring, and clicking opens the help.
    bindHost("mac-laptop");
    useSessionHostOnlineMock.mockReturnValue(false);
    useChatStore.setState({ gitBranch: null, contextWindow: null, tokensUsed: null });
    const onShowReconnectHelp = vi.fn();
    renderComposer({ onShowReconnectHelp });

    expect(statusLine()).toBeNull();
    const badge = screen.getByTestId("composer-host-select");
    expect(badge.tagName).toBe("BUTTON");
    expect(badge).toHaveAccessibleName("Host mac-laptop, offline");
    fireEvent.keyDown(badge, { key: "ArrowDown" });
    fireEvent.click(screen.getByRole("menuitem", { name: "Reconnect host" }));
    expect(onShowReconnectHelp).toHaveBeenCalledTimes(1);
  });

  it.each([true, false])(
    "places host and model controls beside overflow only on mobile (%s)",
    (mobile) => {
      const mediaQuery = window.matchMedia("(max-width: 1180.98px)");
      vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
        ...mediaQuery,
        media: query,
        matches: mobile && query === "(max-width: 1180.98px)",
      }));
      bindHost("mac-laptop");
      useSessionHostOnlineMock.mockReturnValue(false);
      const onShowReconnectHelp = vi.fn();
      render(
        <MemoryRouter>
          <MobileHeaderControlsProvider>
            <TooltipProvider>
              <MobileHeaderButtonGroup data-testid="header-actions">
                <MobileHeaderControlsSlot sessionId="conv_test" />
                <MobileHeaderButton aria-label="Conversation actions">…</MobileHeaderButton>
              </MobileHeaderButtonGroup>
              <Composer {...composerProps({ onShowReconnectHelp })} />
            </TooltipProvider>
          </MobileHeaderControlsProvider>
        </MemoryRouter>,
      );

      const host = screen.getByTestId("composer-host-select");
      const harness = screen.getByTestId("composer-config-gear");
      const group = screen.getByTestId("header-actions");
      const actions = screen.getByTestId("composer-action-row");
      if (mobile) {
        expect(group).toContainElement(host);
        expect(actions).not.toContainElement(host);
        expect(group).toContainElement(harness);
        expect(actions).not.toContainElement(harness);
        // Phone keeps the session status bar above the composer, without host/model.
        const bar = screen.getByTestId("composer-workspace-controls");
        expect(bar).not.toContainElement(host);
        expect(bar).toContainElement(screen.getByTestId("standing-approval-chip-stub"));
        expect(bar).toContainElement(screen.getByTestId("auto-rotation-chip-stub"));
        expect(group).not.toContainElement(screen.getByTestId("standing-approval-chip-stub"));
        expect(group.querySelectorAll(".glass-surface")).toHaveLength(1);
        expect(group).toHaveClass("rounded-[18px]");
        expect(screen.getByTestId("composer-host-icon")).toHaveClass("size-5");
        expect(host).toHaveClass("[--icon-container-default:18px]");
        expect(harness).toHaveClass("[--icon-container-default:18px]");
        expect(harness.querySelector("img, svg")).toHaveClass("size-5");
        expect(
          host.compareDocumentPosition(
            screen.getByRole("button", { name: "Conversation actions" }),
          ) & Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
      } else {
        expect(actions).toContainElement(host);
        expect(group).not.toContainElement(host);
        expect(actions).toContainElement(harness);
        expect(group).not.toContainElement(harness);
        expect(screen.getByTestId("composer-workspace-controls")).toBeInTheDocument();
        expect(group.querySelector(".glass-surface")).toBeNull();
      }
      fireEvent.keyDown(host, { key: "ArrowDown" });
      fireEvent.click(screen.getByRole("menuitem", { name: "Reconnect host" }));
      expect(onShowReconnectHelp).toHaveBeenCalledTimes(1);
      fireEvent.keyDown(harness, { key: "ArrowDown" });
      expect(screen.getByTestId("composer-agent-menu")).toBeInTheDocument();
    },
  );

  it.each([false, true])(
    "shows the icon-only model resolution warning in the lower status row on both desktop and phone (mobile=%s)",
    (mobile) => {
      const mediaQuery = window.matchMedia("(max-width: 767.98px)");
      vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
        ...mediaQuery,
        media: query,
        matches: mobile && query === "(max-width: 767.98px)",
      }));
      useSessionMock.mockReturnValue({
        session: {
          id: "conv_test",
          harness: "claude-native",
          requested: "opus",
          launched: "opus",
          running: "claude-sonnet-5-5",
          codexModelOptions: [{ id: "opus", model: "claude-opus-5-5", displayName: "Opus 5.5" }],
          labels: {},
        },
        isLoading: false,
        error: null,
      });

      const { rerender } = render(
        <MemoryRouter>
          <MobileHeaderControlsProvider>
            <TooltipProvider>
              <MobileHeaderButtonGroup data-testid="header-actions">
                <MobileHeaderControlsSlot sessionId="conv_test" />
              </MobileHeaderButtonGroup>
              <Composer {...composerProps()} />
            </TooltipProvider>
          </MobileHeaderControlsProvider>
        </MemoryRouter>,
      );

      const bar = screen.getByTestId("composer-workspace-controls");
      const statusGroup = screen.getByTestId("composer-status-indicators");
      const header = screen.getByTestId("header-actions");
      const warning = screen.getByTestId("model-resolution-warning");
      expect(bar).toContainElement(warning);
      expect(statusGroup).toHaveClass("gap-0");
      expect(statusGroup).toContainElement(warning);
      expect(header).not.toContainElement(warning);
      expect(warning).toHaveAccessibleName("Model resolution warning");
      expect(warning).toHaveClass("h-8", "min-w-8", "px-1.5", "md:h-6", "md:min-w-6", "md:px-1");
      expect(warning.textContent?.trim()).toBe("");
      fireEvent.click(warning);
      expect(screen.getByTestId("model-resolution-popover")).toHaveTextContent("claude-sonnet-5-5");

      // Matching alias hides the warning completely.
      useSessionMock.mockReturnValue({
        session: {
          id: "conv_test",
          harness: "claude-native",
          requested: "opus",
          launched: "opus",
          running: "claude-opus-5-5",
          codexModelOptions: [{ id: "opus", model: "claude-opus-5-5", displayName: "Opus 5.5" }],
          labels: {},
        },
        isLoading: false,
        error: null,
      });
      rerender(
        <MemoryRouter>
          <MobileHeaderControlsProvider>
            <TooltipProvider>
              <MobileHeaderButtonGroup data-testid="header-actions">
                <MobileHeaderControlsSlot sessionId="conv_test" />
              </MobileHeaderButtonGroup>
              <Composer {...composerProps()} />
            </TooltipProvider>
          </MobileHeaderControlsProvider>
        </MemoryRouter>,
      );
      expect(screen.queryByTestId("model-resolution-warning")).toBeNull();
    },
  );

  it("keeps the tray hidden for a session with no host and nothing else to show", () => {
    // onShowReconnectHelp is now passed for every session, so it must not
    // resurrect an empty tray on a session with no host badge to hang it on.
    useChatStore.setState({ gitBranch: null, contextWindow: null, tokensUsed: null });
    renderComposer({ onShowReconnectHelp: vi.fn() });

    expect(statusLine()).toBeNull();
  });

  it("hides the host badge on a sub-agent session", () => {
    // A child session repurposes the header's left slot for the back
    // affordance, so the host badge stays hidden there as it did before. Sub-
    // agents are never host-bound (host_id is null), so they can't be
    // host_offline anyway — a stranded child is local_stranded, handled by the
    // banner elsewhere.
    bindHost("mac-laptop");
    useComposerGitStatusMock.mockReturnValue(
      composerGitStatus({
        branch: "geist",
        branchState: "ready",
        isWorktree: true,
        worktreePath: "/workspace/geist",
      }),
    );
    renderComposer({ subAgentLabel: "check-eligibility" });

    expect(screen.queryByTestId("composer-host-select")).toBeNull();
    expect(screen.getByTestId("composer-git-branch")).toBeInTheDocument();
  });
});

describe("formatCodexRateLimits", () => {
  it("prefers the active model bucket and omits unavailable periods", () => {
    expect(
      formatCodexRateLimits(
        {
          captured_at: 1_900_000_000,
          limits: [
            {
              limit_id: "codex",
              windows: [{ kind: "primary", used_percent: 40, window_duration_mins: 300 }],
            },
            {
              limit_id: "spark",
              limit_name: "gpt-5.6-luna",
              windows: [
                { kind: "primary", used_percent: 2.4, window_duration_mins: 300 },
                { kind: "secondary", used_percent: 9.7, window_duration_mins: 10_080 },
              ],
            },
          ],
        },
        "gpt-5.6-luna",
        1_900_000_100,
      )?.text,
    ).toBe("5h:2% w:10%");
  });

  it("expires the last measured data when no newer sample exists", () => {
    expect(
      formatCodexRateLimits(
        {
          captured_at: 1,
          limits: [
            {
              limit_id: "codex",
              windows: [{ kind: "primary", used_percent: 1, window_duration_mins: 300 }],
            },
          ],
        },
        null,
        3602,
      ),
    ).toBeNull();
  });

  it("renders multi-primary provider label with real zero and never falls back to cache", () => {
    bindHost("host-alpha");
    const now = Math.floor(Date.now() / 1000);
    const sourceKey = usageContextSourceKey({
      hostId: "host_a1b2",
      agentName: "codex",
      harness: "codex-native",
      model: "cxrouter/model-m1",
    });
    localStorage.setItem(
      USAGE_CONTEXT_STORAGE_KEY,
      JSON.stringify({
        version: 6,
        showProviderUsageLimits: true,
        overrides: {},
        lastProviderUsageLimits: {
          [sourceKey]: {
            provider: "Codex",
            scope: "Codex",
            pool: "pool-alpha",
            capturedAt: now,
            windows: [{ label: "5h", ariaLabel: "5 hour", usedPercent: 91 }],
          },
        },
      }),
    );
    useChatStore.setState({
      boundAgentName: "codex",
      sessionHarness: "codex-native",
      llmModel: "cxrouter/model-m1",
    });

    const setItemSpy = vi.spyOn(Storage.prototype, "setItem");
    try {
      const { rerender } = renderComposer({
        modelPickerKind: "codex",
        codexRateLimits: {
          session_provider: "alpha",
          route_expires_at: now + 600,
          captured_at: now,
          limits: [],
          pool: "pool-alpha",
          provider_usage_limits: {
            provider: "Codex",
            scope: "alpha",
            pool: "pool-alpha",
            capturedAt: now,
            windows: [
              { label: "5h", ariaLabel: "5 hour", usedPercent: 0, freshUntil: now + 60 },
              { label: "w", ariaLabel: "weekly", usedPercent: 33, freshUntil: now - 1 },
            ],
          },
        },
      });
      expect(screen.getByTestId("composer-session-provider")).toHaveTextContent("alpha");
      // Expired window drops immediately while the fresh window stays, with zero cache writes.
      expect(screen.getByTestId("composer-provider-usage-limits")).toHaveTextContent("5h:0%");
      expect(screen.getByTestId("composer-provider-usage-limits")).not.toHaveTextContent("w:33%");
      expect(setItemSpy).not.toHaveBeenCalled();

      // Expired route_expires_at clears both label and figures without showing stale 91%.
      rerender(
        <MemoryRouter initialEntries={["/c/session-line"]}>
          <TooltipProvider>
            <Composer
              {...composerProps({
                modelPickerKind: "codex",
                codexRateLimits: {
                  session_provider: "alpha",
                  route_expires_at: now - 1,
                  captured_at: now,
                  limits: [],
                  pool: "pool-alpha",
                  provider_usage_limits: {
                    provider: "Codex",
                    scope: "alpha",
                    pool: "pool-alpha",
                    capturedAt: now,
                    windows: [{ label: "5h", ariaLabel: "5 hour", usedPercent: 0 }],
                  },
                },
              })}
            />
          </TooltipProvider>
        </MemoryRouter>,
      );
      expect(screen.queryByTestId("composer-session-provider")).toBeNull();
      expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();

      // Single-primary mode omits the provider name while keeping percentages.
      rerender(
        <MemoryRouter initialEntries={["/c/session-line"]}>
          <TooltipProvider>
            <Composer
              {...composerProps({
                modelPickerKind: "codex",
                codexRateLimits: {
                  session_provider: null,
                  route_expires_at: now + 600,
                  captured_at: now,
                  limits: [],
                  pool: "pool-alpha",
                  provider_usage_limits: {
                    provider: "Codex",
                    scope: "Codex",
                    pool: "pool-alpha",
                    capturedAt: now,
                    windows: [{ label: "5h", ariaLabel: "5 hour", usedPercent: 12 }],
                  },
                },
              })}
            />
          </TooltipProvider>
        </MemoryRouter>,
      );
      expect(screen.queryByTestId("composer-session-provider")).toBeNull();
      expect(screen.getByTestId("composer-provider-usage-limits")).toHaveTextContent("5h:12%");
      expect(setItemSpy).not.toHaveBeenCalled();
    } finally {
      setItemSpy.mockRestore();
    }
  });

  it("drops fractional-deadline wire windows and clears provider on fake timer ticks", () => {
    const baseMs = 1_800_000_000_000;
    const baseSeconds = baseMs / 1000;
    vi.useFakeTimers();
    vi.setSystemTime(new Date(baseMs));
    const setItemSpy = vi.spyOn(Storage.prototype, "setItem");
    try {
      useChatStore.setState({
        boundAgentName: "codex",
        sessionHarness: "codex-native",
        llmModel: "cxrouter/model-m1",
      });
      const wireLimits = providerUsageLimitsFromWire({
        provider: "Codex",
        scope: "alpha",
        pool: "pool-alpha",
        captured_at: baseSeconds,
        windows: [
          {
            label: "5h",
            aria_label: "5 hour",
            used_percent: 12,
            fresh_until: baseSeconds + 0.5,
            resets_at: baseSeconds + 10,
          },
          {
            label: "w",
            aria_label: "weekly",
            used_percent: 34,
            fresh_until: baseSeconds + 10,
            resets_at: baseSeconds + 1.5,
          },
        ],
      });
      expect(wireLimits).not.toBeNull();
      renderComposer({
        modelPickerKind: "codex",
        codexRateLimits: {
          session_provider: "alpha",
          route_expires_at: baseSeconds + 3,
          captured_at: baseSeconds,
          limits: [],
          pool: "pool-alpha",
          provider_usage_limits: wireLimits,
        },
      });
      expect(screen.getByTestId("composer-session-provider")).toHaveTextContent("alpha");
      expect(screen.getByTestId("composer-provider-usage-limits")).toHaveTextContent("5h:12%");
      expect(screen.getByTestId("composer-provider-usage-limits")).toHaveTextContent("w:34%");

      act(() => {
        vi.advanceTimersByTime(550);
      });
      expect(screen.getByTestId("composer-session-provider")).toHaveTextContent("alpha");
      expect(screen.getByTestId("composer-provider-usage-limits")).not.toHaveTextContent("5h:12%");
      expect(screen.getByTestId("composer-provider-usage-limits")).toHaveTextContent("w:34%");

      act(() => {
        vi.advanceTimersByTime(1000);
      });
      expect(screen.getByTestId("composer-session-provider")).toHaveTextContent("alpha");
      expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();

      act(() => {
        vi.advanceTimersByTime(1500);
      });
      expect(screen.queryByTestId("composer-session-provider")).toBeNull();
      expect(screen.queryByTestId("composer-provider-usage-limits")).toBeNull();
      expect(setItemSpy).not.toHaveBeenCalled();
    } finally {
      setItemSpy.mockRestore();
      vi.useRealTimers();
    }
  });
});

describe("composerHarnessLabel", () => {
  it("reads native wrappers as the bare vendor name", () => {
    expect(composerHarnessLabel("claude", null, "claude-native")).toBe("Claude");
    expect(composerHarnessLabel("codex", null, "codex-native")).toBe("Codex");
  });

  it("reads SDK agents as '<Agent> (<Harness>)'", () => {
    expect(composerHarnessLabel(null, "polly", "pi")).toBe("Polly (Pi)");
  });

  // A Claude Code sub-agent's sub_agent_name is the Task tool's
  // `subagent_type` ("general-purpose"), and the child reuses the parent's
  // claude-native agent row — so without the wrapper the label reads
  // "General-purpose" instead of naming the product running it.
  it("reads a native sub-agent child as its vendor, not the vendor-side agent type", () => {
    expect(
      composerHarnessLabel(
        null,
        "general-purpose",
        "claude-native",
        BRAIN_HARNESS_LABELS,
        "claude-code-native-ui-subagent",
      ),
    ).toBe("Claude Code");
    expect(
      composerHarnessLabel(
        null,
        "reviewer",
        null,
        BRAIN_HARNESS_LABELS,
        "codex-native-ui-subagent",
      ),
    ).toBe("Codex");
  });

  it("falls back to the agent name alone when the harness is unmapped", () => {
    expect(composerHarnessLabel(null, "polly", "some-unknown-harness")).toBe("Polly");
    expect(composerHarnessLabel(null, "polly", null)).toBe("Polly");
  });

  it("returns null when nothing is known", () => {
    expect(composerHarnessLabel(null, null, null)).toBeNull();
  });
});

describe("formatModelEffortStatusLabel", () => {
  it("uses the Codex display name from model metadata", () => {
    expect(
      formatModelEffortStatusLabel("gpt-5.5", "xhigh", [
        {
          id: "gpt-5.5",
          model: "databricks-gpt-5-5",
          displayName: "codex says GPT-5.5",
          defaultReasoningEffort: "high",
          supportedReasoningEfforts: [
            { reasoningEffort: "low", description: "Low" },
            { reasoningEffort: "medium", description: "Medium" },
            { reasoningEffort: "high", description: "High" },
            { reasoningEffort: "xhigh", description: "Extra high" },
          ],
          isDefault: true,
        },
      ]),
    ).toBe("codex says GPT-5.5 xHigh");
  });

  it("leaves unknown model ids raw", () => {
    expect(formatModelEffortStatusLabel("gpt-5.5", "xhigh")).toBe("gpt-5.5 xHigh");
    expect(formatModelEffortStatusLabel("databricks-gpt-5-5", "xhigh")).toBe(
      "databricks-gpt-5-5 xHigh",
    );
  });

  it("resolves an exact Claude alias to its catalog display name", () => {
    expect(
      formatModelEffortStatusLabel("sonnet[1m]", "high", [
        { id: "sonnet[1m]", model: "claude-sonnet-5[1m]", displayName: "Sonnet 5 (1M context)" },
      ]),
    ).toBe("Sonnet 5 (1M context) High");
  });

  it("preserves a catalog-less Claude alias without claiming a version", () => {
    expect(formatModelEffortStatusLabel("sonnet[1m]", "high")).toBe("sonnet[1m] High");
    expect(formatModelEffortStatusLabel("opus[1m]", null)).toBe("opus[1m]");
  });

  it("preserves catalog-less IDs verbatim", () => {
    expect(formatModelEffortStatusLabel("sonnet", null)).toBe("sonnet");
    expect(formatModelEffortStatusLabel("sonnet_5", null)).toBe("sonnet_5");
    expect(formatModelEffortStatusLabel("fable", null)).toBe("fable");
  });

  it("omits missing pieces", () => {
    expect(formatModelEffortStatusLabel("opus", null)).toBe("opus");
    expect(formatModelEffortStatusLabel(null, "low")).toBe("Low");
    expect(formatModelEffortStatusLabel(null, null)).toBeNull();
  });
});
