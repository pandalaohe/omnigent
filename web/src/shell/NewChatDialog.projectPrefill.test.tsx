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
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

vi.mock("@/pages/settings/sessionChoice/NewChatChoiceNotice", () => ({
  NewChatChoiceNotice: () => null,
}));
import {
  useConversations as useTestConversations,
  useProjectConfig,
  useProjectHostRoots,
  useProjects,
} from "@/hooks/useConversations";

vi.mock("@/hooks/useSidebarData", async () => ({
  useLoadedConversations: () => useTestConversations(),
  useOptionalLoadedConversations: () => useTestConversations().data,
  ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(
    () => useTestConversations().data,
  ),
}));

vi.mock("@/hooks/useSkills", () => ({
  useSkills: () => ({ skills: [], skillsStatus: "ready", refetch: vi.fn() }),
}));
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as CustomAgentsApiModule from "@/lib/customAgentsApi";
import type * as HostWorktreesModule from "@/hooks/useHostWorktrees";
import type * as AgentLabelsModule from "@/lib/agentLabels";
import type * as CallingDefaultsApiModule from "@/lib/callingDefaultsApi";
import type * as ProjectsApiModule from "@/lib/projectsApi";

// The calling-defaults chain is a server read; each case controls what it
// resolves. The default implementation mirrors the old web-side config seeds
// so cases that don't care about a per-host default keep their shape.
vi.mock("@/lib/callingDefaultsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof CallingDefaultsApiModule>()),
  resolveCallingDefaults: vi.fn(),
  listCallingDefaultCatalogs: vi.fn(),
}));
vi.mock("@/lib/agentControlsApi", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useAgentControls: vi.fn(() => ({ data: undefined, isLoading: false, isError: false })),
}));
// The collaboration read behind the base-branch fallback; cases that care set
// a code repository, the default is a project with none.
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApiModule>()),
  getProjectCollaboration: vi.fn(),
}));
import {
  listCallingDefaultCatalogs,
  resolveCallingDefaults,
  type CallingDefaultsCatalogRow,
  type CallingDefaultsResolution,
} from "@/lib/callingDefaultsApi";
import { readCallingLast } from "@/lib/callingDefaults";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";

import type * as IdentityModule from "@/lib/identity";
import { authenticatedFetch } from "@/lib/identity";
import * as serverOrigin from "@/lib/serverOrigin";
import type * as SandboxProfilesModule from "@/lib/sandboxProfilesApi";
import { fetchSandboxProfiles } from "@/lib/sandboxProfilesApi";
import type { Host } from "@/hooks/useHosts";
import { useHostModelOptions, useHosts } from "@/hooks/useHosts";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import type { ProjectCollaboration, ProjectConfig, ProjectHostRoots } from "@/lib/projectsApi";
import { getProjectCollaboration } from "@/lib/projectsApi";
import { useHostWorktrees } from "@/hooks/useHostWorktrees";
import type { HostWorktree } from "@/hooks/useHostWorktrees";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { NewChatLandingScreen, resetLandingDraft } from "./NewChatDialog";
import {
  initializeUserPreferencesSync,
  resetUserPreferencesSyncForTests,
} from "@/lib/userPreferencesSync";
import { TooltipProvider } from "@/components/ui/tooltip";

const navigateMock = vi.fn();

vi.mock("@/lib/sandboxProfilesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxProfilesModule>()),
  fetchSandboxProfiles: vi.fn(),
}));

const RECENT_KEY = "omnigent:recent-workspaces";
const RECENT_WORKSPACE = "/opt/work/universe/src/foo";
const REPO = "/opt/work/projects/alpha";

// Mutable so a test can simulate clicking another project's pencil (the
// screen stays mounted; only the param changes).
let searchParams = new URLSearchParams("project=Alpha");
const replaceSearchParamsMock = vi.fn();
vi.mock("@/lib/routing", () => ({
  useLocation: () => ({ hash: "", state: null }),
  useReplaceSearchParams: () => replaceSearchParamsMock,
  useNavigate: () => navigateMock,
  useSearchParams: () => [searchParams, vi.fn()],
}));

vi.mock("@/store/chatStore", () => ({
  setPendingInitialPrompt: vi.fn(),
  useChatStore: () => null,
}));

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(() => null),
  resolveIdentity: vi.fn(async () => null),
}));
// Fork mod: the landing screen lists custom agents; upstream's tree has no
// such call, so this mock has no upstream counterpart.
vi.mock("@/lib/customAgentsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof CustomAgentsApiModule>()),
  useCustomAgents: vi.fn(() => ({ data: [] })),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: vi.fn(),
  useNewChatHostId: vi.fn(() => null),
  useHostModelOptions: vi.fn(() => ({ data: [] })),
  useInstallHarness: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useInstallingHarnesses: vi.fn(() => new Set<string>()),
}));
import type * as AvailableAgentsModule from "@/hooks/useAvailableAgents";

vi.mock("@/hooks/useAvailableAgents", async (importOriginal) => ({
  ...(await importOriginal<typeof AvailableAgentsModule>()),
  useAvailableAgents: vi.fn(),
  // Opening the agent picker prefetches details per row; no-op here.
  prefetchAvailableAgentDetails: vi.fn(),
}));
vi.mock("@/hooks/useHostFilesystem", () => ({
  useHostFilesystem: () => ({ data: undefined }),
  useHostFilesystemRoots: () => ({ data: undefined, isLoading: false, error: null }),
  useCreateHostDirectory: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useHostWorktrees", async (importOriginal) => ({
  ...(await importOriginal<typeof HostWorktreesModule>()),
  useHostWorktrees: vi.fn(),
  hostWorktreesQueryOptions: (hostId: string, repoPath: string) => ({
    queryKey: ["host-worktrees", hostId, repoPath],
    queryFn: async () => [],
  }),
}));
vi.mock("@/hooks/useDirectorySessions", () => ({
  useDirectorySessions: () => ({ data: [] }),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useRunnerHealthRegistration: () => new Map<string, boolean>(),
}));
// The project list + config are the unit under test's inputs — stub the hooks
// so each case controls them without HTTP-layer plumbing.
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useProjects: vi.fn(),
  useProjectConfig: vi.fn(),
  useProjectHostRoots: vi.fn(),
  // The landing reads useConversations to decide hasNoSessions (the empty-state
  // import affordance); stub it so it doesn't fire an authenticatedFetch that
  // lands at mock.calls[0] and skews these create-POST call assertions.
  useConversations: () => ({ data: undefined }),
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabelsModule>()),
  useBrainHarnessLabels: () => ({ "claude-sdk": "Claude SDK" }),
  // Stub so the setup dialog's hook doesn't fire its own /v1/harnesses fetch
  // (which would skew the create-flow call-count assertions here).
  useHarnessSetupSteps: () => ({}),
}));

function host(overrides: Partial<Host> = {}): Host {
  return {
    host_id: "host_1",
    name: "corey-laptop",
    owner: "corey",
    status: "online",
    ...overrides,
  };
}

function agent(overrides: Partial<AvailableAgent> = {}): AvailableAgent {
  return {
    id: "ag_hello",
    name: "hello_world",
    display_name: "Hello World",
    description: null,
    harness: "claude-sdk",
    skills: [],
    ...overrides,
  };
}

function setProjectConfig(config: ProjectConfig | undefined, isLoading = false): void {
  vi.mocked(useProjectConfig).mockReturnValue({ data: config, isLoading } as ReturnType<
    typeof useProjectConfig
  >);
}

function rootsForConfig(config: ProjectConfig | undefined): ProjectHostRoots {
  const hostId = config?.host_id;
  const configHostId = hostId && hostId !== "__sandbox__" ? hostId : null;
  return {
    roots:
      configHostId && config?.workspace
        ? [{ host_id: configHostId, workspace: config.workspace, source: "config" }]
        : [],
    default_host_id: configHostId,
    default_host_reason: configHostId ? "config" : "none",
  };
}

function setProjects(
  data: { id: string | null; name: string }[] | undefined,
  isLoading = false,
): void {
  vi.mocked(useProjects).mockReturnValue({ data, isLoading } as ReturnType<typeof useProjects>);
}

/** Serve a git repo (has an is_main worktree) at REPO; [] elsewhere. */
function setRepoIsGit(): void {
  vi.mocked(useHostWorktrees).mockImplementation((hostId, path) => {
    const known = hostId === "host_1" && path === REPO;
    return {
      data: known
        ? ([
            {
              path: REPO,
              branch: "main",
              is_main: true,
              detached: false,
            },
          ] as HostWorktree[])
        : ([] as HostWorktree[]),
      isError: false,
    } as ReturnType<typeof useHostWorktrees>;
  });
}

function renderLanding(onClose?: () => void): {
  rerender: (ui: ReactNode) => void;
  unmount: () => void;
} {
  const info: ServerInfo = {
    accounts_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    enabled_connections: [],
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    sharing_mode: "on",
    public_sharing_enabled: true,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: { harness_install: false },
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const { rerender, unmount } = render(<NewChatLandingScreen onClose={onClose} />, {
    wrapper: Wrapper,
  });
  return { rerender, unmount };
}

/**
 * Same as renderLanding, but with the managed-sandbox host option enabled.
 * `sandboxProviders` lists every offered provider; omitted means only the default.
 */
function renderSandboxLanding(
  sandboxProviders?: string[],
  onClose?: () => void,
): { rerender: (ui: ReactNode) => void } {
  const info: ServerInfo = {
    accounts_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    enabled_connections: [],
    managed_sandboxes_enabled: true,
    sandbox_provider: "modal",
    sandbox_providers: sandboxProviders,
    sharing_mode: "on",
    public_sharing_enabled: true,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: { harness_install: false, sandbox_profiles: true },
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const { rerender } = render(<NewChatLandingScreen onClose={onClose} />, { wrapper: Wrapper });
  return { rerender };
}

/** Render with Smart Routing enabled so a routing-eligible native agent can turn it on. */
function renderRoutingLanding(): { rerender: (ui: ReactNode) => void; unmount: () => void } {
  const info: ServerInfo = {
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
    smart_routing_enabled: true,
    smart_routing_sources: { external: true, oss: false },
    features: { harness_install: false },
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const { rerender, unmount } = render(<NewChatLandingScreen />, { wrapper: Wrapper });
  return { rerender, unmount };
}

/**
 * Open the picker and commit (select + close) an agent by clicking its row.
 * The composed agents these tests use live under the custom-agent "Other..."
 * submenu, so drill in when the row isn't already listed inline.
 */
function selectAgent(agentId: string): void {
  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
  }
  fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
  const selectedRow = screen.queryByTestId(`new-chat-landing-agent-${agentId}`);
  if (selectedRow) fireEvent.keyDown(selectedRow, { key: "Escape" });
}

async function submitAndReadBody(): Promise<Record<string, unknown>> {
  vi.mocked(authenticatedFetch).mockResolvedValueOnce({
    ok: true,
    json: () => Promise.resolve({ id: "conv_new" }),
  } as Response);
  fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
    target: { value: "hello" },
  });
  // A project base may be held until the collaboration read settles.
  const submit = screen.getByTestId("new-chat-landing-submit");
  await waitFor(() => expect(submit).toBeEnabled());
  fireEvent.click(submit);
  await waitFor(() =>
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.some(([url, init]) => url === "/v1/sessions" && init?.method === "POST"),
    ).toBe(true),
  );
  const [, init] = vi
    .mocked(authenticatedFetch)
    .mock.calls.find(
      ([url, requestInit]) => url === "/v1/sessions" && requestInit?.method === "POST",
    ) as [string, RequestInit];
  return JSON.parse(init.body as string) as Record<string, unknown>;
}

async function expectNoProjectRoot(): Promise<void> {
  expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAttribute(
    "aria-label",
    "Working directory: Not selected",
  );
  fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
    target: { value: "hello" },
  });
  const submit = screen.getByTestId("new-chat-landing-submit");
  expect(submit).toBeDisabled();
  fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
  expect(await screen.findByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
    "This project has no directory on",
  );
  expect(
    vi
      .mocked(authenticatedFetch)
      .mock.calls.filter(([url, init]) => url === "/v1/sessions" && init?.method === "POST"),
  ).toHaveLength(0);
}

beforeEach(() => {
  navigateMock.mockReset();
  vi.mocked(authenticatedFetch).mockReset();
  vi.mocked(fetchSandboxProfiles).mockReset().mockResolvedValue({
    profiles: [],
    managed_providers: [],
    next_cursor: null,
  });
  // The landing draft is module-scoped and survives unmount by design; clear it
  // so a case that never submits can't leak its state into the next test.
  resetLandingDraft();
  searchParams = new URLSearchParams("project=Alpha");
  // The module-scoped landing draft survives unmounts by design; clear it so
  // one test's parked draft can't seed the next one.
  resetLandingDraft();
  localStorage.clear();
  localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [RECENT_WORKSPACE] }));
  setHostsAndAgents();
  setRepoIsGit();
  setProjects([
    { id: "proj_alpha", name: "Alpha" },
    { id: "proj_beta", name: "Beta" },
  ]);
  // No stored config by default.
  setProjectConfig({});
  vi.mocked(useProjectHostRoots).mockImplementation((id) => {
    const config = id === null ? undefined : vi.mocked(useProjectConfig)(id).data;
    return {
      data: id === null ? undefined : rootsForConfig(config),
      isLoading: false,
      isError: false,
    } as ReturnType<typeof useProjectHostRoots>;
  });
  vi.mocked(listCallingDefaultCatalogs).mockResolvedValue([]);
  vi.mocked(getProjectCollaboration).mockReset();
  vi.mocked(getProjectCollaboration).mockResolvedValue({
    repositories: [],
    bindings: [],
    problems: [],
  });
  mockResolveFromConfig();
});

function setHostsAndAgents(): void {
  vi.mocked(useHosts).mockReturnValue({ data: [host()] } as ReturnType<typeof useHosts>);
  vi.mocked(useAvailableAgents).mockReturnValue({
    data: [agent(), agent({ id: "ag_other", name: "other", display_name: "Other" })],
  } as ReturnType<typeof useAvailableAgents>);
}

function resolution(overrides: Partial<CallingDefaultsResolution> = {}): CallingDefaultsResolution {
  return {
    agent_id: null,
    harness: null,
    model: null,
    effort: null,
    sources: {},
    problems: [],
    ...overrides,
  };
}

/**
 * A default resolve that mirrors the project config the way the server chain
 * would: the configured agent, its harness, and the legacy project model.
 * Cases about per-host defaults override the mock outright.
 */
function mockResolveFromConfig(): void {
  vi.mocked(resolveCallingDefaults).mockImplementation(async (options = {}) => {
    const config = options.projectId
      ? vi.mocked(useProjectConfig)(options.projectId).data
      : undefined;
    const agentId = options.agentId ?? config?.agent_id ?? null;
    const row = agentId
      ? (vi.mocked(useAvailableAgents)().data ?? []).find((candidate) => candidate.id === agentId)
      : undefined;
    return resolution({
      agent_id: agentId,
      harness: row?.harness ?? null,
      model: config?.model ?? null,
    });
  });
}

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("NewChatLandingScreen project prefill", () => {
  it.each([false, true])("forwards the toolbar close action (sandbox=%s)", async (sandbox) => {
    const onClose = vi.fn();
    if (sandbox) {
      renderSandboxLanding(undefined, onClose);
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
      expect(await screen.findByTestId("new-chat-landing-repo-chip")).toBeInTheDocument();
    } else {
      renderLanding(onClose);
      expect(await screen.findByTestId("new-chat-landing-workspace-chip")).toBeInTheDocument();
    }
    fireEvent.click(screen.getByRole("button", { name: "Close new session composer" }));
    expect(onClose).toHaveBeenCalledOnce();
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("discards project A's parked draft slots so project B's remount seeds B's defaults", async () => {
    const BETA_REPO = "/opt/work/projects/beta";
    // Distinct stored defaults per project: Alpha pins ag_other + its repo,
    // Beta pins ag_hello + a different repo.
    vi.mocked(useProjectConfig).mockImplementation((id) => {
      const data =
        id === "proj_beta"
          ? { host_id: "host_1", workspace: BETA_REPO, agent_id: "ag_hello" }
          : { host_id: "host_1", workspace: REPO, agent_id: "ag_other" };
      return { data, isLoading: false } as ReturnType<typeof useProjectConfig>;
    });

    // Visit project Alpha: its defaults seed, and unmounting parks them in
    // the module-scoped landing draft (deliberately NOT reset here).
    searchParams = new URLSearchParams("project=Alpha");
    const { unmount } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    unmount();

    // Remount under project Beta: Alpha's drafted agent/workspace must yield
    // to Beta's stored defaults (the prefill writes are fill-empty-only, so a
    // restored draft would otherwise win every slot).
    searchParams = new URLSearchParams("project=Beta");
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("beta"),
    );
    const body = await submitAndReadBody();
    // Beta's resolved agent replaced Alpha's drafted pick; the create sends
    // the value it shows, under Beta's project_id. The workspace stayed a
    // config-value, so it is omitted for server default-fill.
    expect(body.project_id).toBe("proj_beta");
    expect(body.agent_id).toBe("ag_hello");
    expect("workspace" in body).toBe(false);
  });

  it("keeps the draft's prompt, attachment and picked agent on a same-project remount", async () => {
    // Same project back and forth: the draft is the user's in-progress
    // composition for THIS project, so an explicit agent pick must survive
    // the unmount/remount — only a project switch discards it.
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_hello" });
    const { unmount } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    selectAgent("ag_other");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Unsent project draft" },
    });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [new File(["data"], "diagram.png", { type: "image/png" })] },
    });
    expect(screen.getByAltText("diagram.png")).toBeInTheDocument();
    unmount();

    renderLanding();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(
      "Unsent project draft [image 1] ",
    );
    expect(screen.getByAltText("diagram.png")).toBeInTheDocument();
    const body = await submitAndReadBody();
    // The explicit pick differs from the config agent, so it rides
    // explicitly; the untouched config workspace is omitted (default-fill).
    expect(body.agent_id).toBe("ag_other");
    expect("workspace" in body).toBe(false);
    expect(body.project_id).toBe("proj_alpha");
  });

  it("carries a pinned session-scoped config agent into the create body over last-agent-id", async () => {
    // The configured agent is only resolvable through discovery's pinning
    // (a session-derived row, absent from the plain catalog); a stored
    // last-agent-id must not displace it.
    localStorage.setItem("omnigent:last-agent-id", "ag_hello");
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent(),
        agent({
          id: "ag_pinned",
          name: "deploy-bot",
          display_name: "Deploy-bot",
          sessionId: "conv_anchor",
        }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_pinned" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    // The resolved agent held over last-agent-id and rides explicitly.
    expect(body.project_id).toBe("proj_alpha");
    expect(body.agent_id).toBe("ag_pinned");
    expect("workspace" in body).toBe(false);
    // The composer must thread the seeded agent into discovery's pins —
    // that's what makes the session-scoped row above resolvable at all.
    expect(
      vi
        .mocked(useAvailableAgents)
        .mock.calls.some(([opts]) => opts?.pinnedAgentIds?.includes("ag_pinned") ?? false),
    ).toBe(true);
  });

  it("surfaces an explicit unavailable state instead of substituting an agent the config pinned", async () => {
    // The configured agent resolves nowhere (catalog, scan, and pinned lookup
    // all missed it). The composer must say so and block submit — not fall
    // back to last-agent-id or the picker's first row.
    localStorage.setItem("omnigent:last-agent-id", "ag_hello");
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_gone" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain(
        "Agent unavailable",
      ),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "hello" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.filter(([url, init]) => url === "/v1/sessions" && init?.method === "POST"),
    ).toHaveLength(0);

    // Recovery: an explicit pick clears the state and submit goes through
    // with the agent the user actually chose.
    selectAgent("ag_other");
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Other"),
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe("ag_other");
  });

  it("seeds host / workspace / agent from the stored config", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    expect(body.host_id).toBe("host_1");
    // The resolved agent is sent explicitly; the untouched workspace seed is
    // omitted for server default-fill.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect(body.agent_id).toBe("ag_other");
    // No opt-in worktree → no git block.
    expect(body.git).toBeUndefined();
  });

  it("creates a fresh worktree when the config opts in", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    renderLanding();

    const body = await submitAndReadBody();
    expect(body.host_id).toBe("host_1");
    expect("workspace" in body).toBe(false);
    // The branch name is generated client-side, so `git` is always explicit.
    expect((body.git as { branch_name: string }).branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("does NOT create a worktree when the config omits use_worktree", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO });
    renderLanding();

    const body = await submitAndReadBody();
    expect("workspace" in body).toBe(false);
    expect(body.git).toBeUndefined();
  });

  it("suppresses stored project git defaults after switching to a non-git workspace", async () => {
    const config = {
      host_id: "host_1",
      workspace: REPO,
      git: { branch_name: "feature/project-default" },
    };
    setProjectConfig(config);
    renderLanding();

    const worktree = screen.getByTestId("new-chat-landing-branch-chip");
    await waitFor(() => expect(worktree).toBeEnabled());
    fireEvent.click(worktree);
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/explicit-worktree" },
    });
    expect(worktree).toHaveTextContent("feature/explicit-worktree");

    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    fireEvent.click(screen.getByRole("button", { name: RECENT_WORKSPACE }));
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
      `Working directory: ${RECENT_WORKSPACE}`,
    );
    await waitFor(() =>
      expect(screen.queryByTestId("new-chat-landing-branch-chip")).not.toBeInTheDocument(),
    );

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.workspace).toBe(RECENT_WORKSPACE);
    // Explicit null prevents the server from restoring the project's git default.
    expect(body.git).toBeNull();
  });

  function renderWithNamedHost() {
    // A loopback server with one host uses a platform-dependent local label.
    const origin = vi.spyOn(serverOrigin, "isCurrentServerLocal").mockReturnValue(false);
    onTestFinished(() => origin.mockRestore());
    renderLanding();
  }

  it("leaves the directory empty when the project has no config", async () => {
    setProjectConfig({});
    renderWithNamedHost();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAttribute(
        "aria-label",
        expect.stringContaining("corey-laptop"),
      ),
    );
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent("Hello World");
    await expectNoProjectRoot();
  });

  it("seeds the config host but leaves its missing root empty", async () => {
    setProjectConfig({ host_id: "host_1" });
    renderWithNamedHost();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAttribute(
        "aria-label",
        expect.stringContaining("corey-laptop"),
      ),
    );
    await expectNoProjectRoot();
  });

  it("waits for the projects list before the calling seed can resolve", async () => {
    // The projects list resolves name → id; until it loads the id is falsely
    // null, so no resolve can run. The seed must WAIT rather than settle on
    // the generic default, or the stored default agent would never apply.
    setProjects(undefined, true); // still loading
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    const { rerender } = renderLanding();

    // Projects finish loading → the resolve runs and the agent seeds.
    setProjects([{ id: "proj_alpha", name: "Alpha" }]);
    rerender(<NewChatLandingScreen />);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Other/),
    );

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.agent_id).toBe("ag_other");
  });

  it("reseeds from the new project when another pencil is clicked while mounted", async () => {
    const BETA_REPO = "/opt/work/projects/beta";
    vi.mocked(useProjectConfig).mockImplementation((id) => {
      const data =
        id === "proj_beta"
          ? { host_id: "host_1", workspace: BETA_REPO, agent_id: "ag_other" }
          : { host_id: "host_1", workspace: REPO };
      return { data, isLoading: false } as ReturnType<typeof useProjectConfig>;
    });
    const { rerender } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    searchParams = new URLSearchParams("project=Beta");
    rerender(<NewChatLandingScreen />);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("beta"),
    );
    const body = await submitAndReadBody();
    // Reseeded to Beta's resolve (the chip check above proves the UI); the
    // workspace stayed a config-value, omitted under Beta's project_id.
    expect(body.project_id).toBe("proj_beta");
    expect("workspace" in body).toBe(false);
    expect(body.agent_id).toBe("ag_other");
  });

  it("clears the sandbox repository and profile on an in-place project switch", async () => {
    // Mounted mirror of the unmount/remount sandbox-leak case: clicking
    // another project's pencil only changes `?project=` — the screen never
    // unmounts, so the draft-restore strip can't help. The reset effect must
    // clear the staged repo/branch or project Beta's sandbox silently clones
    // project Alpha's repository.
    vi.mocked(fetchSandboxProfiles).mockResolvedValue({
      profiles: [
        {
          id: "large",
          name: "Large workspace",
          provider: "modal",
          revision: "revision-1",
          description: "",
        },
      ],
      managed_providers: ["modal"],
      next_cursor: null,
    });
    const { rerender } = renderSandboxLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.click(await screen.findByRole("button", { name: "Sandbox profile: Choose profile" }));
    fireEvent.click(screen.getByRole("option", { name: "Large workspace" }));
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "https://github.com/org/alpha-repo" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-add"));
    await screen.findByTestId("new-chat-landing-repo-row");
    expect(screen.getByTestId("new-chat-landing-repo-chip").textContent).toContain("alpha-repo");

    // Click project Beta's pencil: the param changes in place.
    searchParams = new URLSearchParams("project=Beta");
    rerender(<NewChatLandingScreen />);

    // The sticky host pick re-selects the sandbox, but Alpha's staged repo
    // is gone. The profile picked in Alpha is the last picked, so Beta starts on it.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-repo-chip").textContent).toContain("Repository"),
    );
    expect(
      await screen.findByRole("button", { name: "Sandbox profile: Large workspace" }),
    ).toBeVisible();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.host_type).toBe("managed");
    // No repos carried over → an empty workspaces list; workspace stays pinned
    // to explicit null under Beta's project_id (a managed create rejects a
    // default-filled path) — not Alpha's repo.
    expect(body.workspaces).toEqual([]);
    expect(body.workspace).toBeNull();
    expect(body.project_id).toBe("proj_beta");
    expect(body.sandbox_profile_id).toBe("large");
  });

  it("reseeds the SAME project after its stored defaults change (edited then re-opened)", async () => {
    const EDITED_REPO = "/opt/work/projects/alpha-edited";
    // First open reads the original config.
    setProjectConfig({ host_id: "host_1", workspace: REPO });
    const { rerender } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    // User edits the project's defaults; the save seeds the fresh config into
    // the cache, so a re-open of the SAME project (`?project=Alpha` unchanged)
    // must pick up the new workspace rather than latch onto the settled seed.
    setProjectConfig({ host_id: "host_1", workspace: EDITED_REPO });
    rerender(<NewChatLandingScreen />);

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain(
        "alpha-edited",
      ),
    );
    const body = await submitAndReadBody();
    // The chip check above proves the edited workspace reseeded; being a
    // config-value again, the create omits it for default-fill.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
  });

  it("keeps the offline config host and its root selected without creating", async () => {
    vi.mocked(useHosts).mockReturnValue({
      data: [host(), host({ host_id: "host_off", name: "sleepy", status: "offline" })],
    } as ReturnType<typeof useHosts>);
    setProjectConfig({ host_id: "host_off", workspace: "/somewhere" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAttribute(
        "aria-label",
        expect.stringContaining("sleepy"),
      ),
    );
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAttribute(
      "aria-label",
      "Working directory: /somewhere",
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "hello" },
    });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.filter(([url, init]) => url === "/v1/sessions" && init?.method === "POST"),
    ).toHaveLength(0);
  });

  // A repo with a main work tree plus one linked worktree. `git worktree list`
  // returns both for any path inside the repo, so the probe (keyed on the
  // recent-workspace path) and the post-redirect main query both resolve here.
  const MAIN_REPO = "/opt/work/projects/gamma";
  const LINKED_WORKTREE = "/opt/work/projects/gamma-worktrees/feature-x";
  const WORKTREE_LIST: HostWorktree[] = [
    {
      path: MAIN_REPO,
      branch: "main",
      is_main: true,
      detached: false,
    },
    {
      path: LINKED_WORKTREE,
      branch: "feature/x",
      is_main: false,
      detached: false,
    },
  ];

  function setWorktreeRepo(): void {
    vi.mocked(useHostWorktrees).mockImplementation((hostId, path) => {
      const inRepo = hostId === "host_1" && (path === MAIN_REPO || path === LINKED_WORKTREE);
      return {
        data: inRepo ? WORKTREE_LIST : ([] as HostWorktree[]),
        isPlaceholderData: false,
        isError: false,
      } as ReturnType<typeof useHostWorktrees>;
    });
  }

  it("does not use a recent worktree as a missing project root even with a base branch", async () => {
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [LINKED_WORKTREE] }));
    setWorktreeRepo();
    setProjectConfig({ host_id: "host_1", base_branch: "develop" });
    renderLanding();

    await expectNoProjectRoot();
    expect(screen.queryByTestId("new-chat-landing-branch-chip")).not.toBeInTheDocument();
  });

  it("does not bind a recent worktree when the project has no root", async () => {
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [LINKED_WORKTREE] }));
    setWorktreeRepo();
    setProjectConfig({ host_id: "host_1" });
    renderLanding();

    await expectNoProjectRoot();
    expect(screen.queryByTestId("new-chat-landing-branch-chip")).not.toBeInTheDocument();
  });

  it("does not fork-fresh when the project config supplies its own workspace", async () => {
    // The config seeds its own workspace (MAIN_REPO) even though a default base
    // branch is set and the recent path is a linked worktree. The fork-fresh
    // redirect must NOT hijack that into a worktree launch: the auto-seed is a
    // no-op on a non-empty field, so no branch is generated and the session
    // starts plainly in the configured directory.
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [LINKED_WORKTREE] }));
    setWorktreeRepo();
    setProjectConfig({ host_id: "host_1", workspace: MAIN_REPO, base_branch: "develop" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("gamma"),
    );
    const body = await submitAndReadBody();
    // Config workspace held (chip check above) → omitted for default-fill.
    expect("workspace" in body).toBe(false);
    // Plain launch — no worktree fork was manufactured from the config workspace.
    expect(body.git).toBeUndefined();
  });

  it("retracts a config-opted-in worktree branch when the project config drops it (re-opened after edit)", async () => {
    // The composer stays mounted across a pencil re-open; a stored config that
    // opts in seeds a `worktree-xxxx` branch. If the user edits the project to
    // turn the worktree default off and re-opens, the previously-seeded branch
    // must be retracted rather than lingering (the seed effect only fills an
    // empty branch and never clears on its own).
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    const { rerender } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    // Config now explicitly opts out; re-open the same project. The reseed clears
    // the composer, so the seed effect re-evaluates against the new (off) config
    // and the previously-seeded worktree branch must not come back.
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: false });
    rerender(<NewChatLandingScreen />);

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    // Config workspace held → omitted under Alpha's project_id for
    // default-fill; the retracted branch stays retracted.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect(body.git).toBeUndefined();
  });

  // ── Project default model ── the server resolve seeds the composer's model
  // pick (→ create-body model_override) for the effective agent. These pin
  // the seed itself plus the two races around it: the localStorage memory is
  // not consulted on project visits, and an async-arriving config must not
  // clobber a pick the user already committed.
  const CLAUDE_AGENT_ID = "ag_claude";
  const HARNESS_OPTIONS_KEY = "omnigent:last-mode-by-harness";

  function setClaudeAgentAndModels(): void {
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent(),
        agent({
          id: CLAUDE_AGENT_ID,
          name: "claude-native-ui",
          display_name: "Claude Code",
          harness: "claude-native",
        }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [
        { id: "opus", displayName: "Opus" },
        { id: "sonnet", displayName: "Sonnet" },
      ],
    } as ReturnType<typeof useHostModelOptions>);
  }

  it("seeds the create body's model_override from the project's stored default model", async () => {
    setClaudeAgentAndModels();
    setProjectConfig({
      host_id: "host_1",
      workspace: REPO,
      agent_id: CLAUDE_AGENT_ID,
      model: "opus",
    });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    // The waitFor above proves the resolved agent is selected; the resolved
    // model rides explicitly.
    expect(body.model_override).toBe("opus");
  });

  it("outranks the remembered per-harness pick with the project default", async () => {
    setClaudeAgentAndModels();
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "sonnet" } }),
    );
    setProjectConfig({
      host_id: "host_1",
      workspace: REPO,
      agent_id: CLAUDE_AGENT_ID,
      model: "opus",
    });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    expect(body.model_override).toBe("opus");
  });

  it("keeps the remembered per-harness model out of a project visit", async () => {
    // Project visits resolve model / effort from the server chain, so the
    // localStorage memory is not consulted: with no resolved model the create
    // sends no override (the harness default), not the remembered pick.
    setClaudeAgentAndModels();
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "sonnet" } }),
    );
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: CLAUDE_AGENT_ID });
    vi.mocked(resolveCallingDefaults).mockResolvedValue(
      resolution({ agent_id: CLAUDE_AGENT_ID, harness: "claude-native" }),
    );
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    expect(body.model_override).toBeUndefined();
  });

  it("does not clobber a user's committed model pick when the project config arrives late", async () => {
    // The config's model can resolve (or refresh) after the composer is
    // interactive; a pick the user already committed via the config modal
    // must survive that async arrival.
    setClaudeAgentAndModels();
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: CLAUDE_AGENT_ID });
    const { rerender } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    // Commit "Sonnet" through the agent-config modal (the user's explicit pick).
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-select"));
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${CLAUDE_AGENT_ID}`));
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Sonnet" }));
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });

    // The project default (Opus) lands afterwards — it must not reseed.
    setProjectConfig({
      host_id: "host_1",
      workspace: REPO,
      agent_id: CLAUDE_AGENT_ID,
      model: "opus",
    });
    rerender(<NewChatLandingScreen />);

    const body = await submitAndReadBody();
    expect(body.model_override).toBe("sonnet");
  });

  it("lets the project default win over a landing draft that restored Smart Routing on", async () => {
    // Cross-review edge (OMNI-5841 Polly note #1): a parked landing draft can
    // restore costControlMode="on". On the remount, the project default must
    // still win — the model-seed clears the restored routing before the
    // routing-seed effect early-returns for the valid pin — so the create pins
    // the model and does NOT also send routing (which would silently drop it).
    setClaudeAgentAndModels();
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: CLAUDE_AGENT_ID });
    const { unmount } = renderRoutingLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    // Turn Smart Routing on via the config modal, then park the draft by
    // unmounting (submittedRef stays false → landingDraft keeps routing "on").
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-select"));
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${CLAUDE_AGENT_ID}`));
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" }));
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });
    unmount();

    // Remount for the SAME project, now with a stored model default. The
    // restored routing draft must not shadow the pin.
    setProjectConfig({
      host_id: "host_1",
      workspace: REPO,
      agent_id: CLAUDE_AGENT_ID,
      model: "opus",
    });
    renderRoutingLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    const body = await submitAndReadBody();
    expect(body.model_override).toBe("opus");
    expect(body.cost_control_mode_override).not.toBe("on");
  });

  it("does not use a recent workspace when the project has no root and the probe errors", async () => {
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [LINKED_WORKTREE] }));
    vi.mocked(useHostWorktrees).mockReturnValue({
      data: undefined,
      isPlaceholderData: false,
      isError: true,
    } as ReturnType<typeof useHostWorktrees>);
    setProjectConfig({ host_id: "host_1", base_branch: "develop" });
    renderLanding();

    await expectNoProjectRoot();
  });
});

// The user-global "always use a worktree" default (Settings › Git, stored in
// localStorage) makes new sessions in any git workspace start in a fresh
// worktree. Precedence: a project's explicit `use_worktree` (true OR false)
// wins; an unset project falls through to this global default. These cases pin
// the full global × project matrix.
const ALWAYS_WORKTREE_KEY = "omnigent:worktree-defaults";

describe("NewChatLandingScreen global always-use-worktree default", () => {
  it("uses a server default hydrated after the composer opens", async () => {
    searchParams = new URLSearchParams("");
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [REPO] }));
    renderLanding();
    await waitFor(() => expect(branchLabel()).toBe("None"));
    await act(async () => {
      await initializeUserPreferencesSync(
        {
          version: 1,
          settings: {
            worktree_defaults: { alwaysUseWorktree: true },
          },
        },
        vi.fn(),
      );
    });
    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));
    resetUserPreferencesSyncForTests();
  });
  // The compact header exposes the visible branch/request label separately
  // from its state-specific accessible description.
  function branchLabel(): string {
    return screen.getByTestId("new-chat-landing-branch-chip").textContent ?? "";
  }

  it("seeds a worktree in a plain (non-project) git workspace when the global default is on", async () => {
    // A plain visit with no project. The recent workspace is a git repo, so the
    // global default alone drives the worktree seed.
    searchParams = new URLSearchParams("");
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [REPO] }));
    localStorage.setItem(ALWAYS_WORKTREE_KEY, JSON.stringify({ alwaysUseWorktree: true }));
    renderLanding();

    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));
    const body = await submitAndReadBody();
    expect(body.workspace).toBe(REPO);
    expect((body.git as { branch_name: string }).branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("does NOT seed a worktree in a plain git workspace when the global default is off", async () => {
    searchParams = new URLSearchParams("");
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [REPO] }));
    // Global default unset (off).
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    expect(body.workspace).toBe(REPO);
    expect(body.git).toBeUndefined();
  });

  it("applies the global default to a project whose config leaves use_worktree unset", async () => {
    // Project config sets host/workspace but no worktree preference → falls
    // through to the global default (on).
    localStorage.setItem(ALWAYS_WORKTREE_KEY, JSON.stringify({ alwaysUseWorktree: true }));
    setProjectConfig({ host_id: "host_1", workspace: REPO });
    renderLanding();

    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));
    const body = await submitAndReadBody();
    // Untouched config workspace → omitted under the project_id create; the
    // client-generated branch is always explicit.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect((body.git as { branch_name: string }).branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("lets a project's explicit opt-out win over the global default (global on, project false)", async () => {
    // A project that stored `use_worktree: false` overrides the global on — no
    // worktree despite the global default.
    localStorage.setItem(ALWAYS_WORKTREE_KEY, JSON.stringify({ alwaysUseWorktree: true }));
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: false });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    // Untouched config workspace → omitted under the project_id create.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect(body.git).toBeUndefined();
  });

  it("lets a project's explicit opt-in win over the global default (global off, project true)", async () => {
    // Global default off, but a project that stored `use_worktree: true` still
    // gets a worktree.
    // Global default unset (off).
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    renderLanding();

    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));
    const body = await submitAndReadBody();
    // Untouched config workspace → omitted under the project_id create; the
    // client-generated branch is always explicit.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect((body.git as { branch_name: string }).branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("does not seed a worktree for a non-git workspace even when the global default is on", async () => {
    // The global default only applies to git repos — RECENT_WORKSPACE is not a
    // git repo (no is_main worktree), so nothing is seeded.
    searchParams = new URLSearchParams("");
    localStorage.setItem(ALWAYS_WORKTREE_KEY, JSON.stringify({ alwaysUseWorktree: true }));
    // RECENT_WORKSPACE (the default recent) is not the git REPO.
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).not.toBe(""),
    );
    const body = await submitAndReadBody();
    expect(body.workspace).toBe(RECENT_WORKSPACE);
    expect(body.git).toBeUndefined();
  });

  it("retracts a globally-seeded worktree branch after the default is turned off and the composer remounts", async () => {
    // The reported bug: the composer preserves its state across unmount (module-
    // scoped draft) — e.g. a trip to Settings to flip the toggle — and remounts
    // from it. A branch the global default auto-seeded must not survive once the
    // default is off; it should retract to a plain launch on the next mount.
    searchParams = new URLSearchParams("");
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [REPO] }));
    localStorage.setItem(ALWAYS_WORKTREE_KEY, JSON.stringify({ alwaysUseWorktree: true }));

    const first = renderLanding();
    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));

    // Leave the composer (draft preserved), turn the global default off, come
    // back. The remount reads the preserved `worktree-xxxx` branch, and the
    // retraction effect must clear it now that the default is off.
    first.unmount();
    localStorage.removeItem(ALWAYS_WORKTREE_KEY);
    renderLanding();

    await waitFor(() => expect(branchLabel()).toBe("None"));
    const body = await submitAndReadBody();
    expect(body.workspace).toBe(REPO);
    expect(body.git).toBeUndefined();
  });
});

// The base-branch field seed order: project `base_branch` → the project's code
// repository default branch (Code settings) → the user-global default → blank.
describe("NewChatLandingScreen base-branch seed order", () => {
  const GLOBAL_BASE_KEY = "omnigent:default-base-branch";

  function collaborationWith(defaultBranch: string): ProjectCollaboration {
    return {
      repositories: [
        {
          id: "r_web",
          project_id: "proj_alpha",
          name: "web",
          role: "code",
          remote_url: "https://git.example.test/team/web.git",
          default_branch: defaultBranch,
          context_manifest_path: "",
          revision: 1,
          created_at: 1,
          updated_at: null,
        },
      ],
      bindings: [],
      problems: [],
    };
  }

  function setProjectCodeRepository(defaultBranch: string): void {
    vi.mocked(getProjectCollaboration).mockResolvedValue(collaborationWith(defaultBranch));
  }

  /** Wait for the worktree opt-in's auto-seeded branch, then open the menu. */
  async function openBaseBranchField(): Promise<void> {
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-branch-chip").textContent).toMatch(
        /^worktree-[0-9a-f]{8}$/,
      ),
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
  }

  it("prefers the project's stored base_branch", async () => {
    localStorage.setItem(GLOBAL_BASE_KEY, "main");
    setProjectConfig({
      host_id: "host_1",
      workspace: REPO,
      use_worktree: true,
      base_branch: "develop",
    });
    setProjectCodeRepository("release");
    renderLanding();
    await openBaseBranchField();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("develop"),
    );
  });

  it("falls back to the code repository's default branch", async () => {
    localStorage.setItem(GLOBAL_BASE_KEY, "main");
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    setProjectCodeRepository("release");
    renderLanding();
    await openBaseBranchField();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("release"),
    );
  });

  it("falls back to the user-global default when the project has no code repository", async () => {
    localStorage.setItem(GLOBAL_BASE_KEY, "main");
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    renderLanding();
    await openBaseBranchField();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("main"),
    );
  });

  it("leaves the base branch blank when nothing supplies a default", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    renderLanding();
    await openBaseBranchField();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue(""),
    );
  });

  it("holds submit until the collaboration read settles, then seeds its branch", async () => {
    localStorage.setItem(GLOBAL_BASE_KEY, "main");
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    let resolveCollaboration!: (value: ProjectCollaboration) => void;
    vi.mocked(getProjectCollaboration).mockReturnValue(
      new Promise((resolve) => {
        resolveCollaboration = resolve;
      }),
    );
    renderLanding();
    await openBaseBranchField();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });

    // The untouched base shows the global fallback, but Submit is held.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("main"),
    );
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    fireEvent.pointerMove(screen.getByTestId("new-chat-landing-submit").parentElement!, {
      pointerType: "mouse",
    });
    expect(await screen.findByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
      "Loading project defaults…",
    );

    await act(async () => {
      resolveCollaboration(collaborationWith("release"));
    });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("release"),
    );
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
  });

  it("falls through to the user-global default when the collaboration read fails", async () => {
    localStorage.setItem(GLOBAL_BASE_KEY, "main");
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    vi.mocked(getProjectCollaboration).mockRejectedValue(new Error("offline"));
    renderLanding();
    await openBaseBranchField();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("main"),
    );
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
  });

  it("keeps a base edit made before the collaboration read settles", async () => {
    localStorage.setItem(GLOBAL_BASE_KEY, "main");
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    let resolveCollaboration!: (value: ProjectCollaboration) => void;
    vi.mocked(getProjectCollaboration).mockReturnValue(
      new Promise((resolve) => {
        resolveCollaboration = resolve;
      }),
    );
    renderLanding();
    await openBaseBranchField();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("main"),
    );

    // An explicit edit does not wait on the read.
    fireEvent.change(screen.getByTestId("new-chat-landing-base-branch-input"), {
      target: { value: "feature" },
    });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());

    await act(async () => {
      resolveCollaboration(collaborationWith("release"));
    });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("feature"),
    );
  });

  it("keeps a cleared base made before the collaboration read settles", async () => {
    localStorage.setItem(GLOBAL_BASE_KEY, "main");
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    let resolveCollaboration!: (value: ProjectCollaboration) => void;
    vi.mocked(getProjectCollaboration).mockReturnValue(
      new Promise((resolve) => {
        resolveCollaboration = resolve;
      }),
    );
    renderLanding();
    await openBaseBranchField();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("main"),
    );

    fireEvent.change(screen.getByTestId("new-chat-landing-base-branch-input"), {
      target: { value: "" },
    });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());

    await act(async () => {
      resolveCollaboration(collaborationWith("release"));
    });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue(""),
    );
  });
});

// K8: a project visit seeds the agent / model / effort from the server
// resolve once the host is known. Touched fields survive a host switch only
// while the new host still offers them (D28/D30); untouched fields follow the
// new host. Carry-over ON prefers the last-used project × host entry.
describe("NewChatLandingScreen calling-defaults seeding", () => {
  const HOST_WORKSTATION = "host_1";
  const HOST_LAPTOP = "host_2";
  const AG_CODEX = "ag_codex";
  const AG_CLAUDE = "ag_claude";
  const LAPTOP_REPO = "/opt/work/projects/alpha-laptop";

  function setTwoHosts(): void {
    vi.mocked(useHosts).mockReturnValue({
      data: [
        host({
          host_id: HOST_WORKSTATION,
          name: "workstation",
          configured_harnesses: { "codex-native": true, "claude-native": true },
        }),
        host({
          host_id: HOST_LAPTOP,
          name: "laptop",
          configured_harnesses: { "claude-native": true },
        }),
      ],
    } as ReturnType<typeof useHosts>);
  }

  function setNativeAgents(): void {
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent({
          id: AG_CODEX,
          name: "codex-native-ui",
          display_name: "Codex",
          harness: "codex-native",
        }),
        agent({
          id: AG_CLAUDE,
          name: "claude-code-native-ui",
          display_name: "Claude Code",
          harness: "claude-native",
        }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
  }

  function setBothRoots(): void {
    vi.mocked(useProjectHostRoots).mockReturnValue({
      data: {
        roots: [
          { host_id: HOST_WORKSTATION, workspace: REPO, source: "config" },
          { host_id: HOST_LAPTOP, workspace: LAPTOP_REPO, source: "binding" },
        ],
        default_host_id: HOST_WORKSTATION,
        default_host_reason: "config",
      },
      isLoading: false,
      isError: false,
    } as ReturnType<typeof useProjectHostRoots>);
  }

  function setModelOptions(): void {
    vi.mocked(useHostModelOptions).mockImplementation((_hostId, harness) => {
      if (harness === "codex-native") {
        return { data: [{ id: "gpt-6-sol" }, { id: "gpt-6-luna" }] } as ReturnType<
          typeof useHostModelOptions
        >;
      }
      if (harness === "claude-native") {
        return { data: [{ id: "opus-5-5" }, { id: "sonnet" }] } as ReturnType<
          typeof useHostModelOptions
        >;
      }
      return { data: [] } as unknown as ReturnType<typeof useHostModelOptions>;
    });
  }

  function catalogRow(
    hostId: string,
    harness: string,
    models: string[],
  ): CallingDefaultsCatalogRow {
    return {
      host_id: hostId,
      harness,
      models: models.map((id) => ({ id })),
      fetched_at: 1,
      stale: false,
      error: null,
    };
  }

  function seedCatalogs(): void {
    vi.mocked(listCallingDefaultCatalogs).mockResolvedValue([
      catalogRow(HOST_WORKSTATION, "codex-native", ["gpt-6-sol", "gpt-6-luna"]),
      catalogRow(HOST_WORKSTATION, "claude-native", ["opus-5-5", "sonnet"]),
      catalogRow(HOST_LAPTOP, "claude-native", ["opus-5-5", "sonnet"]),
    ]);
  }

  /** HOST_WORKSTATION resolves Codex + gpt-6-sol/high; HOST_LAPTOP resolves Claude Code + opus-5-5/xhigh. */
  function seedResolutions(): void {
    vi.mocked(resolveCallingDefaults).mockImplementation(async (options = {}) => {
      if (options.hostId === HOST_LAPTOP || options.agentId === AG_CLAUDE) {
        return resolution({
          agent_id: AG_CLAUDE,
          harness: "claude-native",
          model: "opus-5-5",
          effort: "xhigh",
        });
      }
      return resolution({
        agent_id: AG_CODEX,
        harness: "codex-native",
        model: "gpt-6-sol",
        effort: "high",
      });
    });
  }

  function switchHost(hostId: string): void {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId(`new-chat-landing-host-${hostId}`));
  }

  function pickModelFromGear(agentId: string, modelId: string): void {
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    fireEvent.pointerDown(picker, { button: 0 });
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${agentId}`));
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-model-${modelId}`));
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });
  }

  /** Open the gear and choose a control's "Default" row (a user clear). */
  function clearFromGear(agentId: string, control: "model" | "effort"): void {
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    fireEvent.pointerDown(picker, { button: 0 });
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${agentId}`));
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${control}-default`));
    const menu = screen.queryByTestId(
      control === "model" ? "new-chat-landing-agent-models" : "new-chat-landing-agent-efforts",
    );
    if (menu) fireEvent.keyDown(menu, { key: "Escape" });
  }

  beforeEach(() => {
    setTwoHosts();
    setNativeAgents();
    setBothRoots();
    setModelOptions();
    seedCatalogs();
    seedResolutions();
    setProjectConfig({ host_id: HOST_WORKSTATION, workspace: REPO });
  });

  it("seeds the agent, model, and effort from resolve for the configured host", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.agent_id).toBe(AG_CODEX);
    expect(body.model_override).toBe("gpt-6-sol");
    expect(body.reasoning_effort).toBe("high");
  });

  it("records the created session's calling last for its project and host", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );

    await submitAndReadBody();
    expect(readCallingLast().projects["p:proj_alpha"]?.[HOST_WORKSTATION]).toMatchObject({
      last_agent_id: AG_CODEX,
      agents: { [AG_CODEX]: { harness: "codex-native", model: "gpt-6-sol", effort: "high" } },
    });
  });

  it("follows the new host's resolve for untouched fields after a host switch", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );

    switchHost(HOST_LAPTOP);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_CLAUDE);
    expect(body.model_override).toBe("opus-5-5");
    expect(body.reasoning_effort).toBe("xhigh");
    expect(screen.queryByTestId("new-chat-landing-calling-notice")).toBeNull();
  });

  it("replaces a touched agent that is not available on the new host and names it (scenario 20)", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );
    // Re-pick the seeded agent: an explicit user pick this visit.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${AG_CODEX}`));

    switchHost(HOST_LAPTOP);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    expect(screen.getByTestId("new-chat-landing-calling-notice")).toHaveTextContent(
      "Codex is not available on laptop; using Claude Code.",
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_CLAUDE);
    expect(body.model_override).toBe("opus-5-5");
  });

  it("replaces a touched model the new host does not offer and names it (scenario 21)", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );
    pickModelFromGear(AG_CODEX, "gpt-6-luna");

    switchHost(HOST_LAPTOP);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    expect(screen.getByTestId("new-chat-landing-calling-notice")).toHaveTextContent(
      'Model "gpt-6-luna" is not available on laptop; using "opus-5-5".',
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_CLAUDE);
    expect(body.model_override).toBe("opus-5-5");
  });

  it("keeps a touched model the new host still offers", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );
    pickModelFromGear(AG_CODEX, "gpt-6-luna");
    // The new host runs the same harness and catalog, so both the touched
    // agent and its touched model survive the switch.
    vi.mocked(useHosts).mockReturnValue({
      data: [
        host({
          host_id: HOST_WORKSTATION,
          name: "workstation",
          configured_harnesses: { "codex-native": true, "claude-native": true },
        }),
        host({
          host_id: HOST_LAPTOP,
          name: "laptop",
          configured_harnesses: { "codex-native": true, "claude-native": true },
        }),
      ],
    } as ReturnType<typeof useHosts>);
    vi.mocked(listCallingDefaultCatalogs).mockResolvedValue([
      catalogRow(HOST_WORKSTATION, "codex-native", ["gpt-6-sol", "gpt-6-luna"]),
      catalogRow(HOST_LAPTOP, "codex-native", ["gpt-6-sol", "gpt-6-luna"]),
    ]);

    switchHost(HOST_LAPTOP);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );

    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_CODEX);
    expect(body.model_override).toBe("gpt-6-luna");
    expect(screen.queryByTestId("new-chat-landing-calling-notice")).toBeNull();
  });

  it("seeds carry-over's last agent and its offered model and effort", async () => {
    localStorage.setItem(
      "omnigent:calling-last",
      JSON.stringify({
        enabled: true,
        "p:proj_alpha": {
          [HOST_WORKSTATION]: {
            last_agent_id: AG_CLAUDE,
            agents: {
              [AG_CLAUDE]: {
                harness: "claude-native",
                model: "opus-5-5",
                effort: "xhigh",
                at: 1,
              },
            },
          },
        },
      }),
    );
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_CLAUDE);
    expect(body.model_override).toBe("opus-5-5");
    expect(body.reasoning_effort).toBe("xhigh");
  });

  it("falls back to the resolve result for a carry-over value the host does not offer", async () => {
    localStorage.setItem(
      "omnigent:calling-last",
      JSON.stringify({
        enabled: true,
        "p:proj_alpha": {
          [HOST_WORKSTATION]: {
            last_agent_id: AG_CLAUDE,
            agents: {
              [AG_CLAUDE]: {
                harness: "claude-native",
                model: "retired-model",
                effort: "minimal",
                at: 1,
              },
            },
          },
        },
      }),
    );
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_CLAUDE);
    expect(body.model_override).toBe("opus-5-5");
    // "minimal" is not on the Claude ladder, so the resolve effort wins.
    expect(body.reasoning_effort).toBe("xhigh");
  });

  it("ignores calling-last values while carry-over is OFF", async () => {
    // The history is recorded regardless of the switch; with the switch off
    // the resolve result must seed, even when the remembered agent IS the
    // resolved default.
    localStorage.setItem(
      "omnigent:calling-last",
      JSON.stringify({
        enabled: false,
        "p:proj_alpha": {
          [HOST_WORKSTATION]: {
            last_agent_id: AG_CODEX,
            agents: {
              [AG_CODEX]: {
                harness: "codex-native",
                model: "gpt-6-luna",
                effort: "xhigh",
                at: 1,
              },
            },
          },
        },
      }),
    );
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_CODEX);
    expect(body.model_override).toBe("gpt-6-sol");
    expect(body.reasoning_effort).toBe("high");
  });

  it("hides project-blocked agents, falls back from a carried-over blocked agent, and shows the count line (Scenario 17)", async () => {
    const AG_PI = "ag_pi_native";
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        {
          id: AG_CODEX,
          name: "codex-native-ui",
          display_name: "Codex",
          harness: "codex-native",
          description: null,
          skills: [],
        },
        {
          id: AG_CLAUDE,
          name: "claude-native-ui",
          display_name: "Claude Code",
          harness: "claude-native",
          description: null,
          skills: [],
        },
        {
          id: AG_PI,
          name: "pi-native-ui",
          display_name: "Pi",
          harness: "pi-native",
          description: null,
          skills: [],
        },
      ],
      isLoading: false,
      isError: false,
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof useAvailableAgents>);
    setProjectConfig({
      host_id: HOST_WORKSTATION,
      workspace: REPO,
      calling_defaults: { [HOST_WORKSTATION]: { agent_id: AG_CODEX } },
      blocked_agents: { "*": [AG_PI], [HOST_WORKSTATION]: [AG_CLAUDE] },
    });
    localStorage.setItem(
      "omnigent:calling-last",
      JSON.stringify({
        enabled: true,
        "p:proj_alpha": {
          [HOST_WORKSTATION]: {
            last_agent_id: AG_CLAUDE,
            agents: {
              [AG_CLAUDE]: { harness: "claude-native", model: "opus-5-5", effort: "high", at: 1 },
            },
          },
        },
      }),
    );

    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.queryByTestId(`new-chat-landing-agent-${AG_CLAUDE}`)).toBeNull();
    expect(screen.queryByTestId(`new-chat-landing-agent-${AG_PI}`)).toBeNull();
    expect(screen.getByTestId(`new-chat-landing-agent-${AG_CODEX}`)).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-project-blocked-note")).toHaveTextContent(
      "2 agents blocked for this project on this host",
    );
  });

  it("sends explicit nulls for a model and effort cleared on a project visit", async () => {
    // Codex effort options derive from the model rows' supportedReasoningEfforts;
    // give the seeded models one so the effort control has something to clear.
    vi.mocked(useHostModelOptions).mockImplementation((_hostId, harness) =>
      harness === "codex-native"
        ? ({
            data: [
              { id: "gpt-6-sol", supportedReasoningEfforts: [{ reasoningEffort: "high" }] },
              { id: "gpt-6-luna", supportedReasoningEfforts: [{ reasoningEffort: "high" }] },
            ],
          } as ReturnType<typeof useHostModelOptions>)
        : ({ data: [] } as unknown as ReturnType<typeof useHostModelOptions>),
    );
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );
    // The seed pinned gpt-6-sol / high; the user clears both to Default. The
    // dialog must send the values it shows, or the server refills the project
    // defaults into the session.
    clearFromGear(AG_CODEX, "effort");
    clearFromGear(AG_CODEX, "model");

    const body = await submitAndReadBody();
    expect(body.model_override).toBeNull();
    expect(body.reasoning_effort).toBeNull();
  });

  it("seeds the project agent on a sandbox visit without a concrete host", async () => {
    const AG_SANDBOX = "ag_sandbox_default";
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent({
          id: AG_CODEX,
          name: "codex-native-ui",
          display_name: "Codex",
          harness: "codex-native",
        }),
        agent({
          id: AG_CLAUDE,
          name: "claude-code-native-ui",
          display_name: "Claude Code",
          harness: "claude-native",
        }),
        agent({
          id: AG_SANDBOX,
          name: "sandbox-default",
          display_name: "Sandbox Default",
          harness: "claude-native",
        }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
    setProjectConfig({ host_id: "__sandbox__", agent_id: AG_SANDBOX });
    mockResolveFromConfig();
    renderSandboxLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Sandbox Default/,
      ),
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_SANDBOX);
    // The hostless resolve ran project-only; a sandbox create sends no host_id.
    expect(vi.mocked(resolveCallingDefaults)).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: "proj_alpha",
        hostId: null,
      }),
    );
    expect("host_id" in body).toBe(false);
    expect(body.host_type).toBe("managed");
  });

  it("leaves a non-project visit on the remembered per-harness pick", async () => {
    searchParams = new URLSearchParams("");
    vi.mocked(resolveCallingDefaults).mockClear();
    localStorage.setItem("omnigent:last-agent-id", AG_CLAUDE);
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "claude-native": { model: "sonnet", effort: "low" } }),
    );
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe(AG_CLAUDE);
    expect(body.model_override).toBe("sonnet");
    expect(body.reasoning_effort).toBe("low");
    expect(vi.mocked(resolveCallingDefaults)).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: "",
        hostId: HOST_WORKSTATION,
      }),
    );
  });
});

describe("NewChatLandingScreen project repository prefill", () => {
  const repoUrl = "https://github.com/org/alpha-repo";

  /** Serve one profile for `provider`; the picker fetches on render, so call before rendering. */
  function serveProfile(provider: string): void {
    vi.mocked(fetchSandboxProfiles).mockResolvedValue({
      profiles: [
        {
          id: `${provider}-large`,
          name: `${provider} large`,
          provider,
          revision: "revision-1",
          description: "",
        },
      ],
      managed_providers: [provider],
      next_cursor: null,
    });
  }

  /** Pick the served profile, which enables submit for a sandbox create. */
  async function pickProfile(provider: string): Promise<void> {
    fireEvent.click(await screen.findByRole("button", { name: "Sandbox profile: Choose profile" }));
    fireEvent.click(screen.getByRole("option", { name: `${provider} large` }));
  }

  it("submits a sandbox project's saved repository and branch as its workspace", async () => {
    setProjectConfig({
      host_id: "__sandbox__",
      sandbox_provider: "modal",
      repository: { url: repoUrl, branch: "dev" },
    });
    serveProfile("modal");
    renderSandboxLanding();

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-repo-chip")).toBeVisible());
    await pickProfile("modal");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.host_type).toBe("managed");
    expect(body.workspaces).toEqual([`${repoUrl}#dev`]);
  });

  it("starts on the saved non-default provider when the server offers both", async () => {
    setProjectConfig({
      host_id: "__sandbox__",
      sandbox_provider: "daytona",
      repository: { url: repoUrl },
    });
    serveProfile("daytona");
    renderSandboxLanding(["modal", "daytona"]);

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-repo-chip")).toBeVisible());
    await pickProfile("daytona");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.sandbox_provider).toBe("daytona");
    expect(body.workspaces).toEqual([repoUrl]);
  });

  it("ignores a saved repository URL the picker rejects and leaves submit usable", async () => {
    setProjectConfig({
      host_id: "__sandbox__",
      repository: { url: "not a url" },
    });
    serveProfile("modal");
    renderSandboxLanding();

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-repo-chip")).toBeVisible());
    await pickProfile("modal");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.workspaces).toEqual([]);
  });

  it("ignores a legacy string repository and leaves the composer usable", async () => {
    setProjectConfig({
      host_id: "__sandbox__",
      repository: repoUrl,
    } as unknown as ProjectConfig);
    serveProfile("modal");
    renderSandboxLanding();

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-repo-chip")).toBeVisible());
    await pickProfile("modal");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.workspaces).toEqual([]);
  });
});
