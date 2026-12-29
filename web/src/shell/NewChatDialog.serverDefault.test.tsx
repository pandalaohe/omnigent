import type * as VoiceInputApiModule from "@/lib/voiceInputApi";

vi.mock("@/lib/voiceInputApi", async (importOriginal) => {
  const api = await importOriginal<typeof VoiceInputApiModule>();
  return { ...api, getVoiceInputSettings: vi.fn(async () => api.defaultVoiceInputSettings) };
});
import type * as SandboxModelOptionsModule from "@/hooks/useSandboxModelOptions";

vi.mock("@/hooks/useSandboxModelOptions", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxModelOptionsModule>()),
  useSandboxModelOptions: vi.fn(() => ({
    data: {
      configured: false,
      status: "unconfigured",
      models: [],
      configuration_revision: null,
      provider_label: null,
      default_model: null,
    },
    isLoading: false,
    error: null,
  })),
}));
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/pages/settings/sessionChoice/NewChatChoiceNotice", () => ({
  NewChatChoiceNotice: () => null,
}));
import { useConversations as useTestConversations } from "@/hooks/useConversations";

vi.mock("@/hooks/useSidebarData", async () => ({
  useLoadedConversations: () => useTestConversations(),
  useOptionalLoadedConversations: () => useTestConversations().data,
  ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(
    () => useTestConversations().data,
  ),
}));
vi.mock("@/hooks/useSkills", () => ({
  useSkills: ({ target, enabled }: { target: { agentId?: string } | null; enabled?: boolean }) => ({
    skills:
      useAvailableAgents().data?.find((candidate) => candidate.id === target?.agentId)?.skills ??
      [],
    skillsStatus: enabled === false || target === null ? "unavailable" : "ready",
    refetch: vi.fn(),
  }),
}));
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as UseHostWorktreesModule from "@/hooks/useHostWorktrees";
import type * as AgentRegistryModule from "@/hooks/useAgentRegistry";
import type * as AgentLabelsModule from "@/lib/agentLabels";
import type * as CallingDefaultsApiModule from "@/lib/callingDefaultsApi";
import type * as CustomAgentsApiModule from "@/lib/customAgentsApi";
import type * as IdentityModule from "@/lib/identity";
import type * as ProjectsApiModule from "@/lib/projectsApi";
import type { SessionListWireItem } from "@/lib/sessionListCache";

vi.mock("@/lib/callingDefaultsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof CallingDefaultsApiModule>()),
  resolveCallingDefaults: vi.fn(async () => ({
    agent_id: null,
    harness: null,
    model: null,
    effort: null,
    sources: {},
    problems: [],
  })),
  listCallingDefaultCatalogs: vi.fn(async () => []),
}));
vi.mock("@/lib/agentControlsApi", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useAgentControls: vi.fn(() => ({ data: undefined, isLoading: false, isError: false })),
}));
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApiModule>()),
  getProjectCollaboration: vi.fn(async () => ({
    repositories: [],
    bindings: [],
    problems: [],
  })),
}));

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";

import { useAgentControls } from "@/lib/agentControlsApi";
import { resolveCallingDefaults, type CallingDefaultsResolution } from "@/lib/callingDefaultsApi";
import { authenticatedFetch } from "@/lib/identity";
import type { Host } from "@/hooks/useHosts";
import { useHostModelOptions, useHosts } from "@/hooks/useHosts";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useCustomAgents } from "@/lib/customAgentsApi";
import { NewChatLandingScreen, resetLandingDraft } from "./NewChatDialog";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { TooltipProvider } from "@/components/ui/tooltip";

const navigateMock = vi.fn();
const replaceSearchParamsMock = vi.fn();
const RECENT_KEY = "omnigent:recent-workspaces";
const SEEDED_WORKSPACE = "/opt/work/universe/src/foo";

vi.mock("@/lib/routing", () => ({
  useLocation: () => ({ pathname: "/new", search: "", state: null }),
  useNavigate: () => navigateMock,
  useReplaceSearchParams: () => replaceSearchParamsMock,
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
}));
vi.mock("@/store/chatStore", () => ({
  beginLocalConversation: vi.fn(() => null),
  hydrateLocalConversation: vi.fn(),
  removeLocalConversation: vi.fn(() => false),
  setPendingInitialPrompt: vi.fn(),
  hasPendingLocalMessage: () => true,
  useChatStore: () => null,
}));
vi.mock("@/lib/sessionUpdatesSocket", () => ({
  nextPushedSession: (match: (item: SessionListWireItem) => boolean, signal: AbortSignal) =>
    new Promise<SessionListWireItem | null>((resolve) => {
      signal.addEventListener("abort", () => resolve(null), { once: true });
      void match;
    }),
  sessionUpdatesSocket: {
    subscribeStatus: () => () => {},
    isConnected: () => true,
  },
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(() => null),
  resolveIdentity: vi.fn(async () => null),
}));
vi.mock("@/lib/customAgentsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof CustomAgentsApiModule>()),
  useCustomAgents: vi.fn(() => ({ data: [], isPending: false, error: null })),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: vi.fn(),
  useNewChatHostId: vi.fn(() => null),
  useHostModelOptions: vi.fn(() => ({ data: [], isLoading: false })),
  refreshHostModelOptions: vi.fn(async () => []),
  useInstallHarness: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useInstallingHarnesses: vi.fn(() => new Set<string>()),
}));
import type * as AvailableAgentsModule from "@/hooks/useAvailableAgents";

vi.mock("@/hooks/useAvailableAgents", async (importOriginal) => ({
  ...(await importOriginal<typeof AvailableAgentsModule>()),
  useAvailableAgents: vi.fn(),
  prefetchAvailableAgentDetails: vi.fn(),
}));
vi.mock("@/hooks/useHostFilesystem", () => ({
  useHostFilesystem: () => ({ data: undefined }),
  useHostFilesystemRoots: () => ({ data: undefined, isLoading: false, error: null }),
  useCreateHostDirectory: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useHostWorktrees", async (importOriginal) => ({
  ...(await importOriginal<typeof UseHostWorktreesModule>()),
  useHostWorktrees: () => ({ data: undefined }),
  useVerifiedGitWorktrees: () => [],
}));
vi.mock("@/hooks/useDirectorySessions", () => ({
  useDirectorySessions: () => ({ data: [] }),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useRunnerHealthRegistration: () => new Map<string, boolean>(),
}));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useProjects: () => ({ data: [] }),
  useProjectConfig: () => ({ data: null, isLoading: false }),
  useConversations: () => ({ data: undefined }),
}));
const emptyHarnessCapabilities = vi.hoisted(() => ({}));
vi.mock("@/hooks/useAgentRegistry", async (original) => ({
  ...(await original<typeof AgentRegistryModule>()),
  useAgentRegistry: () => ({
    items: [],
    legacyProducts: {},
    legacyLabels: {},
    isLoading: false,
    isError: false,
    retry: vi.fn(),
  }),
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabelsModule>()),
  useHarnessCapabilities: () => emptyHarnessCapabilities,
  useBrainHarnessLabels: () => ({
    "claude-sdk": "Claude SDK",
    codex: "Codex",
    cursor: "Cursor",
    pi: "Pi",
    antigravity: "Antigravity",
    copilot: "Copilot",
  }),
  useHarnessSetupSteps: () => ({}),
}));

function host(overrides: Partial<Host> = {}): Host {
  return {
    host_id: "host_1",
    name: "workstation",
    owner: "owner",
    status: "online",
    ...overrides,
  };
}

function agent(overrides: Partial<AvailableAgent> = {}): AvailableAgent {
  return {
    id: "ag_pi",
    name: "pi-agent",
    display_name: "Pi",
    description: null,
    harness: "pi",
    skills: [],
    ...overrides,
  };
}

let activeQueryClient: QueryClient | null = null;

function renderLanding(): void {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  activeQueryClient = client;
  const info = {
    accounts_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    enabled_connections: [],
    sharing_mode: "on",
    public_sharing_enabled: true,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: {},
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
  } as ServerInfo;
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  render(<NewChatLandingScreen />, { wrapper: Wrapper });
}

async function waitForWorkspaceSeed(): Promise<void> {
  await waitFor(() =>
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAttribute(
      "aria-label",
      `Working directory: ${SEEDED_WORKSPACE}`,
    ),
  );
}

function openAgentModels(agentId: string): void {
  const picker = screen.getByTestId("new-chat-landing-agent-select");
  fireEvent.pointerDown(picker, { button: 0 });
  if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
    const more =
      screen.queryByTestId("new-chat-landing-harness-more") ??
      screen.queryByTestId("new-chat-landing-custom-agents");
    if (more) fireEvent.click(more);
  }
  if (screen.queryByTestId(`new-chat-landing-agent-config-${agentId}`) == null) {
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
    fireEvent.pointerDown(picker, { button: 0 });
    if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
      const more =
        screen.queryByTestId("new-chat-landing-harness-more") ??
        screen.queryByTestId("new-chat-landing-custom-agents");
      if (more) fireEvent.click(more);
    }
  }
  fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${agentId}`));
}

function closeAgentConfig(): void {
  fireEvent.keyDown(document, { key: "Escape" });
}

function typeMessage(text: string): void {
  fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: text } });
}

function setHosts(rows: Host[]): void {
  vi.mocked(useHosts).mockReturnValue({ data: rows } as ReturnType<typeof useHosts>);
}

function setAgents(rows: AvailableAgent[]): void {
  vi.mocked(useAvailableAgents).mockReturnValue({
    data: rows,
    isLoading: false,
    isError: false,
    isPlaceholderData: false,
  } as unknown as ReturnType<typeof useAvailableAgents>);
}

beforeEach(() => {
  navigateMock.mockReset();
  replaceSearchParamsMock.mockReset();
  vi.mocked(authenticatedFetch).mockReset();
  vi.mocked(resolveCallingDefaults).mockReset().mockResolvedValue({
    agent_id: null,
    harness: null,
    model: null,
    effort: null,
    speed: null,
    permission: null,
    sources: {},
    problems: [],
  });
  vi.mocked(useAgentControls).mockReturnValue({
    data: undefined,
    isLoading: false,
    isError: false,
  } as unknown as ReturnType<typeof useAgentControls>);
  resetLandingDraft();
  localStorage.clear();
  sessionStorage.clear();
  localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [SEEDED_WORKSPACE] }));
  setHosts([host()]);
  setAgents([agent()]);
  vi.mocked(useCustomAgents).mockReturnValue({
    data: [],
    isPending: false,
    error: null,
  } as unknown as ReturnType<typeof useCustomAgents>);
  vi.mocked(useHostModelOptions).mockReturnValue({
    data: [],
    isLoading: false,
  } as unknown as ReturnType<typeof useHostModelOptions>);
});

afterEach(() => {
  cleanup();
  activeQueryClient?.clear();
  activeQueryClient = null;
  localStorage.clear();
});

describe("NewChatLandingScreen server default model resolution", () => {
  const piAgent = () =>
    agent({
      id: "ag_pi",
      name: "pi-sdk",
      harness: "pi",
      display_name: "Pi",
      builtin: true,
      product_of: "pi",
      integration_mode: "cli-subprocess",
    });
  const codexAgent = () =>
    agent({
      id: "ag_codex",
      name: "codex-native-ui",
      harness: "codex-native",
      display_name: "Codex",
    });
  const agAcpAgent = (harness: "ag-acp" | "acp:ag-acp") =>
    agent({ id: "ag_acp", name: "ag-acp-agent", harness, display_name: "AG ACP" });

  function deferServerDefault(
    harness: string,
    defaultModel: string | null,
    agentId: string,
    overrides: Partial<CallingDefaultsResolution> = {},
  ): () => Promise<void> {
    let settle: ((value: CallingDefaultsResolution) => void) | null = null;
    const pending = new Promise<CallingDefaultsResolution>((resolve) => {
      settle = resolve;
    });
    vi.mocked(resolveCallingDefaults).mockReturnValueOnce(pending);
    return async () => {
      await waitFor(() => expect(resolveCallingDefaults).toHaveBeenCalled());
      await act(async () => {
        settle?.({
          agent_id: agentId,
          harness,
          model: null,
          default_model: defaultModel,
          effort: null,
          speed: null,
          permission: null,
          sources: { agent: "master", model: "none", effort: "none" },
          problems: [],
          ...overrides,
        });
        await pending;
      });
    };
  }

  function mockCatalog(models: readonly Record<string, unknown>[]): void {
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: models,
      isLoading: false,
    } as unknown as ReturnType<typeof useHostModelOptions>);
  }

  async function withAgentControls<T>(
    data: Record<string, unknown>,
    fn: () => Promise<T>,
  ): Promise<T> {
    vi.mocked(useAgentControls).mockReturnValue({
      data,
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useAgentControls>);
    try {
      return await fn();
    } finally {
      vi.mocked(useAgentControls).mockReturnValue({
        data: undefined,
        isLoading: false,
        isError: false,
      } as unknown as ReturnType<typeof useAgentControls>);
    }
  }

  it.each([
    ["alias-before-exact", true],
    ["exact-before-alias", false],
  ] as const)("prefers exact Pi nested id over model alias (%s)", async (_order, aliasFirst) => {
    const aliasRow = {
      id: "anthropic/claude-sonnet",
      model: "openrouter/anthropic/claude-sonnet",
      efforts: ["low"],
      defaultReasoningEffort: "low",
    };
    const exactRow = {
      id: "openrouter/anthropic/claude-sonnet",
      model: "proxy/openrouter/anthropic/claude-sonnet",
      efforts: ["high", "xhigh"],
      defaultReasoningEffort: "xhigh",
    };
    setAgents([piAgent()]);
    mockCatalog(aliasFirst ? [aliasRow, exactRow] : [exactRow, aliasRow]);
    const resolveDefault = deferServerDefault("pi", "openrouter/anthropic/claude-sonnet", "ag_pi");

    renderLanding();
    await waitForWorkspaceSeed();
    await resolveDefault();
    openAgentModels("ag_pi");

    expect(await screen.findByTestId("new-chat-landing-agent-effort-high")).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-agent-effort-xhigh")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-agent-effort-low")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-efforts")).toHaveTextContent(
      /Default \(xHigh\)/i,
    );
  });

  it("keeps Pi effort when clearing an explicit pick back to Default with alias before exact", async () => {
    const aliasRow = {
      id: "anthropic/claude-sonnet",
      model: "openrouter/anthropic/claude-sonnet",
      efforts: ["low"],
      defaultReasoningEffort: "low",
    };
    const exactRow = {
      id: "openrouter/anthropic/claude-sonnet",
      model: "proxy/openrouter/anthropic/claude-sonnet",
      efforts: ["high", "xhigh"],
      defaultReasoningEffort: "xhigh",
    };
    setAgents([piAgent()]);
    mockCatalog([aliasRow, exactRow]);
    const resolveDefault = deferServerDefault("pi", "openrouter/anthropic/claude-sonnet", "ag_pi");
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ pi: { model: "openrouter/anthropic/claude-sonnet", effort: "high" } }),
    );
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_pi_default" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    await resolveDefault();
    openAgentModels("ag_pi");
    expect(await screen.findByTestId("new-chat-landing-agent-effort-high")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-default"));
    closeAgentConfig();

    typeMessage("hello");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBe("high");
  });

  it("rejects Pi partial nested slash decoy when exact row is absent", async () => {
    setAgents([piAgent()]);
    mockCatalog([
      {
        id: "claude-sonnet",
        model: "openrouter/anthropic/claude-sonnet",
        isDefault: true,
        efforts: ["low"],
      },
    ]);
    const resolveDefault = deferServerDefault("pi", "openrouter/anthropic/claude-sonnet", "ag_pi");

    renderLanding();
    await waitForWorkspaceSeed();
    openAgentModels("ag_pi");
    expect(await screen.findByTestId("new-chat-landing-agent-effort-low")).toBeInTheDocument();

    await resolveDefault();
    await waitFor(() => expect(screen.queryByTestId("new-chat-landing-agent-efforts")).toBeNull());
  });

  it("does not double-map a resolved Pi server default through chained model_map rules", async () => {
    await withAgentControls(
      {
        version: 1,
        unreadable: false,
        warnings: [],
        document: { version: 1 },
        tiers: {},
        agents: {
          pi: {
            harness: "pi",
            customized: false,
            supports_composite: false,
            composite_relabel_only: false,
            known_modes: [],
            entries: [],
            model_map: {
              "alpha/model-a": "beta/model-b",
              "beta/model-b": "gamma/model-c",
            },
          },
        },
      },
      async () => {
        setAgents([piAgent()]);
        mockCatalog([
          { id: "alpha/model-a", isDefault: true, efforts: ["minimal"] },
          { id: "beta/model-b", efforts: ["high"], defaultReasoningEffort: "high" },
          { id: "gamma/model-c", efforts: ["low"] },
        ]);
        const resolveDefault = deferServerDefault("pi", "beta/model-b", "ag_pi");

        renderLanding();
        await waitForWorkspaceSeed();
        await resolveDefault();
        openAgentModels("ag_pi");

        expect(await screen.findByTestId("new-chat-landing-agent-effort-high")).toBeInTheDocument();
        expect(screen.queryByTestId("new-chat-landing-agent-effort-low")).toBeNull();
        expect(screen.queryByTestId("new-chat-landing-agent-effort-minimal")).toBeNull();
        expect(screen.getByTestId("new-chat-landing-agent-efforts")).toHaveTextContent(
          /Default \(High\)/i,
        );
      },
    );
  });

  it("does not double-map a resolved Pi server default after clearing a concrete server model to Default", async () => {
    await withAgentControls(
      {
        version: 1,
        unreadable: false,
        warnings: [],
        document: { version: 1 },
        tiers: {},
        agents: {
          pi: {
            harness: "pi",
            customized: false,
            supports_composite: false,
            composite_relabel_only: false,
            known_modes: [],
            entries: [],
            model_map: {
              "alpha/model-a": "beta/model-b",
              "beta/model-b": "gamma/model-c",
            },
          },
        },
      },
      async () => {
        setAgents([piAgent()]);
        mockCatalog([
          { id: "alpha/explicit", efforts: ["low"] },
          { id: "alpha/model-a", isDefault: true, efforts: ["minimal"] },
          { id: "beta/model-b", efforts: ["high"], defaultReasoningEffort: "high" },
          { id: "gamma/model-c", efforts: ["low"] },
        ]);
        const resolveDefault = deferServerDefault("pi", "beta/model-b", "ag_pi", {
          model: "alpha/explicit",
          sources: { agent: "master", model: "master", effort: "none" },
        });
        localStorage.setItem(
          "omnigent:last-mode-by-harness",
          JSON.stringify({ pi: { model: "alpha/explicit" } }),
        );

        renderLanding();
        await waitForWorkspaceSeed();
        await resolveDefault();
        openAgentModels("ag_pi");

        expect(await screen.findByTestId("new-chat-landing-agent-effort-low")).toBeInTheDocument();
        expect(screen.queryByTestId("new-chat-landing-agent-effort-high")).toBeNull();

        fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-default"));
        if (screen.queryByTestId("new-chat-landing-agent-models") == null) {
          openAgentModels("ag_pi");
        }
        expect(await screen.findByTestId("new-chat-landing-agent-effort-high")).toBeInTheDocument();
        expect(screen.queryByTestId("new-chat-landing-agent-effort-low")).toBeNull();
        expect(screen.queryByTestId("new-chat-landing-agent-effort-minimal")).toBeNull();
        expect(screen.getByTestId("new-chat-landing-agent-efforts")).toHaveTextContent(
          /Default \(High\)/i,
        );
      },
    );
  });

  it("does not double-map a resolved Codex server default through chained model_map rules", async () => {
    await withAgentControls(
      {
        version: 1,
        unreadable: false,
        warnings: [],
        document: { version: 1 },
        tiers: {},
        agents: {
          "codex-native": {
            harness: "codex-native",
            customized: false,
            supports_composite: false,
            composite_relabel_only: false,
            known_modes: [],
            entries: [],
            model_map: {
              "gpt-a": "gpt-b",
              "gpt-b": "gpt-c",
            },
          },
        },
      },
      async () => {
        setAgents([codexAgent()]);
        mockCatalog([
          {
            id: "gpt-a",
            isDefault: true,
            supportedReasoningEfforts: [{ reasoningEffort: "minimal" }],
          },
          {
            id: "gpt-b",
            serviceTiers: [{ id: "priority", name: "Fast" }],
            supportedReasoningEfforts: [{ reasoningEffort: "xhigh" }],
          },
          {
            id: "gpt-c",
            supportedReasoningEfforts: [{ reasoningEffort: "low" }],
          },
        ]);
        const resolveDefault = deferServerDefault("codex-native", "gpt-b", "ag_codex");

        renderLanding();
        await waitForWorkspaceSeed();
        await resolveDefault();

        expect(await screen.findByRole("button", { name: /^Speed:/ })).toBeInTheDocument();
        openAgentModels("ag_codex");
        expect(
          await screen.findByTestId("new-chat-landing-agent-effort-xhigh"),
        ).toBeInTheDocument();
        expect(screen.queryByTestId("new-chat-landing-agent-effort-low")).toBeNull();
      },
    );
  });

  it("resolves a unique bare Pi server default to its canonical row id", async () => {
    setAgents([piAgent()]);
    mockCatalog([
      {
        id: "litellm/claude-sonnet",
        model: "litellm/claude-sonnet",
        efforts: ["high", "xhigh"],
        defaultReasoningEffort: "high",
      },
      {
        id: "antigravity/gemini-neon",
        model: "antigravity/gemini-neon",
        efforts: ["low"],
      },
    ]);
    const resolveDefault = deferServerDefault("pi", "claude-sonnet", "ag_pi");

    renderLanding();
    await waitForWorkspaceSeed();
    await resolveDefault();
    openAgentModels("ag_pi");

    expect(await screen.findByTestId("new-chat-landing-agent-effort-high")).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-agent-effort-xhigh")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-agent-effort-low")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-efforts")).toHaveTextContent(
      /Default \(High\)/i,
    );
  });

  it("leaves ambiguous bare Pi server defaults unmatched", async () => {
    setAgents([piAgent()]);
    mockCatalog([
      { id: "alpha/shared", isDefault: true, efforts: ["low"] },
      { id: "beta/shared", efforts: ["high"] },
    ]);
    const resolveDefault = deferServerDefault("pi", "shared", "ag_pi");

    renderLanding();
    await waitForWorkspaceSeed();
    openAgentModels("ag_pi");
    expect(await screen.findByTestId("new-chat-landing-agent-effort-low")).toBeInTheDocument();

    await resolveDefault();
    await waitFor(() => expect(screen.queryByTestId("new-chat-landing-agent-efforts")).toBeNull());
  });

  it("matches live gateway provider/<id> Pi alias for server default", async () => {
    setAgents([piAgent()]);
    mockCatalog([
      {
        id: "claude-sonnet",
        model: "litellm/claude-sonnet",
        efforts: ["medium", "high"],
        defaultReasoningEffort: "medium",
      },
    ]);
    const resolveDefault = deferServerDefault("pi", "litellm/claude-sonnet", "ag_pi");

    renderLanding();
    await waitForWorkspaceSeed();
    await resolveDefault();
    openAgentModels("ag_pi");

    expect(await screen.findByTestId("new-chat-landing-agent-effort-medium")).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-agent-effort-high")).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-agent-efforts")).toHaveTextContent(
      /Default \(Medium\)/i,
    );
  });

  it.each(["pi", "ag-acp"] as const)(
    "does not fall back to unrelated isDefault row for unknown server default (%s)",
    async (harness) => {
      const targetAgent = harness === "pi" ? piAgent() : agAcpAgent("ag-acp");
      setAgents([targetAgent]);
      mockCatalog([
        { id: "local/default", isDefault: true, efforts: ["low"], start_efforts: ["low"] },
      ]);
      const resolveDefault = deferServerDefault(harness, "remote/missing", targetAgent.id);

      renderLanding();
      await waitForWorkspaceSeed();
      openAgentModels(targetAgent.id);
      expect(await screen.findByTestId("new-chat-landing-agent-effort-low")).toBeInTheDocument();

      await resolveDefault();
      await waitFor(() =>
        expect(screen.queryByTestId("new-chat-landing-agent-efforts")).toBeNull(),
      );
    },
  );

  it("uses isDefault row when Pi server default is absent", async () => {
    setAgents([piAgent()]);
    mockCatalog([
      {
        id: "local/default",
        isDefault: true,
        efforts: ["medium"],
        defaultReasoningEffort: "medium",
      },
      { id: "local/other", efforts: ["high"] },
    ]);
    const resolveDefault = deferServerDefault("pi", null, "ag_pi");

    renderLanding();
    await waitForWorkspaceSeed();
    await resolveDefault();
    openAgentModels("ag_pi");

    expect(await screen.findByTestId("new-chat-landing-agent-effort-medium")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-agent-effort-high")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-efforts")).toHaveTextContent(
      /Default \(Medium\)/i,
    );
  });

  it.each([
    ["ag-acp", "decoy-before-exact", true],
    ["ag-acp", "exact-before-decoy", false],
    ["acp:ag-acp", "decoy-before-exact", true],
    ["acp:ag-acp", "exact-before-decoy", false],
  ] as const)("prefers exact %s id over model alias (%s)", async (harness, _order, decoyFirst) => {
    const decoy = { id: "decoy", model: "gemini-neon", start_efforts: ["low"] };
    const exact = { id: "gemini-neon", start_efforts: ["high", "xhigh"] };
    setAgents([agAcpAgent(harness)]);
    mockCatalog(decoyFirst ? [decoy, exact] : [exact, decoy]);
    const resolveDefault = deferServerDefault(harness, "gemini-neon", "ag_acp");

    renderLanding();
    await waitForWorkspaceSeed();
    await resolveDefault();
    openAgentModels("ag_acp");

    expect(await screen.findByTestId("new-chat-landing-agent-effort-high")).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-agent-effort-xhigh")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-agent-effort-low")).toBeNull();
  });

  it("rejects AG ACP decoy model alias when exact id is absent", async () => {
    setAgents([agAcpAgent("ag-acp")]);
    mockCatalog([{ id: "decoy", model: "gemini-neon", isDefault: true, start_efforts: ["low"] }]);
    const resolveDefault = deferServerDefault("ag-acp", "gemini-neon", "ag_acp");

    renderLanding();
    await waitForWorkspaceSeed();
    openAgentModels("ag_acp");
    expect(await screen.findByTestId("new-chat-landing-agent-effort-low")).toBeInTheDocument();

    await resolveDefault();
    await waitFor(() => expect(screen.queryByTestId("new-chat-landing-agent-efforts")).toBeNull());
  });

  it("preserves legacy option.model fallback for non-Pi/AG harness server defaults", async () => {
    setAgents([codexAgent()]);
    mockCatalog([
      {
        id: "codex-row",
        model: "gpt-6-sol",
        serviceTiers: [{ id: "priority", name: "Fast" }],
        supportedReasoningEfforts: [{ reasoningEffort: "xhigh" }],
        defaultReasoningEffort: "xhigh",
      },
    ]);
    const resolveDefault = deferServerDefault("codex-native", "gpt-6-sol", "ag_codex");

    renderLanding();
    await waitForWorkspaceSeed();
    await resolveDefault();

    expect(await screen.findByRole("button", { name: /^Speed:/ })).toBeInTheDocument();
    openAgentModels("ag_codex");
    expect(await screen.findByTestId("new-chat-landing-agent-effort-xhigh")).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-agent-efforts")).toHaveTextContent(
      /Default \(xHigh\)/i,
    );
  });
});
