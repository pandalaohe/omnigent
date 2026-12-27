import type { ReactElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Outlet } from "react-router-dom";
import {
  cleanup,
  fireEvent,
  render as renderComponent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CustomAgent } from "@/lib/customAgentsApi";
import type { HarnessCapability } from "@/lib/agentLabels";
import type * as AgentLabels from "@/lib/agentLabels";
import type * as AgentControlsApi from "@/lib/agentControlsApi";
import type * as CallingDefaultsModule from "@/lib/callingDefaults";
import type * as CustomAgentsApi from "@/lib/customAgentsApi";
import type * as UserPreferencesSync from "@/lib/userPreferencesSync";
import { Link, useLocation } from "@/lib/routing";
import App from "@/App";
import { writeAgentBadgePreferences } from "@/lib/agentBadgePreferences";
import { InstalledAgentPreferences } from "@/pages/settings/AgentDetailPreferences";
import { setProjectHostAgent } from "@/lib/projectHostAgents";

vi.mock("@/lib/callingDefaults", async (importOriginal) => {
  const actual = await importOriginal<typeof CallingDefaultsModule>();
  return {
    ...actual,
    saveCallingDefaults: (
      before: Parameters<typeof actual.callingDefaultsPatch>[0],
      after: Parameters<typeof actual.callingDefaultsPatch>[1],
    ) => {
      actual.patchCallingDefaults(actual.callingDefaultsPatch(before, after));
      return Promise.resolve();
    },
  };
});

const mocks = vi.hoisted(() => ({
  hosts: [] as Record<string, unknown>[],
  capabilities: {} as Record<string, HarnessCapability>,
  catalogRows: [] as Record<string, unknown>[],
  listCatalogs: vi.fn(),
  sync: vi.fn(),
  queuePatch: vi.fn(),
  customAgents: [] as CustomAgent[],
  installed: [] as { id: string; name: string; harness: string; integration_mode?: string }[],
  server: [] as {
    id: string;
    name: string;
    display_name: string;
    harness: string;
    description: string | null;
  }[],
  registryItems: [] as Record<string, unknown>[],
  legacyProducts: {} as Record<string, Record<string, unknown>>,
  suppressedNames: new Set<string>(),
  catalogComplete: true,
  rawCatalog: [] as { id: string; name: string }[],
  pinnedAgents: [] as {
    id: string;
    name: string;
    display_name: string;
    harness: string;
    skills: never[];
    description: null;
  }[],
  agentControls: null as AgentControlsApi.AgentControlsSnapshot | null,
  saveAgentControls: vi.fn(),
  resetAgentControls: vi.fn(),
  agents: [
    {
      id: "agent-claude",
      name: "claude-native",
      display_name: "Claude Code",
      harness: "claude-native",
      skills: [],
      description: null,
    },
  ],
}));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: (options?: { pinnedAgentIds?: string[] }) => ({
    data: [
      ...mocks.agents,
      ...mocks.pinnedAgents.filter((agent) => options?.pinnedAgentIds?.includes(agent.id)),
    ],
  }),
  useAgentCatalog: () => ({
    harnessAgents: mocks.rawCatalog,
    suppressedNames: mocks.suppressedNames,
    complete: mocks.catalogComplete,
  }),
}));
vi.mock("@/lib/customAgentsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof CustomAgentsApi>()),
  useCustomAgents: () => ({ data: mocks.customAgents }),
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: mocks.hosts }),
}));
vi.mock("@/lib/callingDefaultsApi", () => ({
  listCallingDefaultCatalogs: () => mocks.listCatalogs(),
  syncCallingDefaults: (options: unknown) => mocks.sync(options),
}));
vi.mock("@/lib/agentControlsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentControlsApi>()),
  useAgentControls: () => ({ data: mocks.agentControls, error: null }),
  useAgentControlsMutations: () => ({
    save: (...args: unknown[]) => mocks.saveAgentControls(...args),
    reset: (...args: unknown[]) => mocks.resetAgentControls(...args),
  }),
}));
vi.mock("@/hooks/useInstructionLayers", () => ({
  useInstructionLayers: () => ({
    data: { data: [], agents: [], order: [], route_sizes: [], size_reminder_chars: 1000 },
    isPending: false,
    isError: false,
    refetch: vi.fn(),
  }),
}));
vi.mock("@/lib/userPreferencesSync", async (importOriginal) => ({
  ...(await importOriginal<typeof UserPreferencesSync>()),
  readLegacyCallingDefaultsDrafts: () => [],
  queueUserPreferencePatch: (...args: unknown[]) => mocks.queuePatch(...args),
}));

vi.mock("@/lib/agentLabels", async (original) => ({
  ...(await original<typeof AgentLabels>()),
  useHarnessCapabilities: () => mocks.capabilities,
}));
vi.mock("@/hooks/useAgentRegistry", async (original) => ({
  ...(await original<Record<string, unknown>>()),
  useAgentRegistry: () => ({
    items: mocks.registryItems,
    serverAgents: mocks.server,
    legacyProducts: mocks.legacyProducts,
  }),
}));
vi.mock("@/hooks/useCustomAgents", () => ({
  useSettingsOwnedAgents: () => ({ data: mocks.installed }),
}));
vi.mock("@/pages/settings/SettingsHarnessesSection", () => ({
  SettingsHarnessesSection: () => null,
  HarnessSessionPickerSettings: () => null,
}));
vi.mock("@/shell/AppShell", () => ({
  AppShell: () => <Outlet />,
}));
vi.mock("@/pages/SettingsPage", async () => {
  const { SettingsAgentsSection } = await import("@/pages/settings/SettingsAgentsSection");
  return { SettingsPage: SettingsAgentsSection };
});
vi.mock("@/pages/NotFoundPage", () => ({
  NotFoundPage: () => <p>Page not found</p>,
}));
vi.mock("@/pages/settings/SettingsCustomAgentsSection", () => ({
  SettingsCustomAgentsSection: () => {
    const location = useLocation();
    return location.state?.fromAgentsTable === true ? (
      <Link to="/settings/agents#agent-settings-table">Return to table</Link>
    ) : null;
  },
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({
    agent_install: true,
    agent_detail: true,
    features: { custom_agents_settings_ui: true },
  }),
}));
import { CallingDefaultsSection } from "./CallingDefaultsSection";

function render(ui: ReactElement, path = "/") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const result = renderComponent(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
  const options = screen.queryByText("New session options")?.closest("details");
  if (options) options.open = true;
  return result;
}

const DEFAULTS_KEY = "omnigent:calling-defaults";
const LAST_KEY = "omnigent:calling-last";

const HOST = {
  host_id: "host-a",
  name: "Alpha",
  owner: "alice",
  status: "online",
  configured_harnesses: {
    "codex-native": true,
    codex: true,
    "claude-native": true,
    "claude-sdk": true,
  },
};

const CATALOG_ROWS = [
  {
    host_id: "host-a",
    harness: "codex-native",
    models: [
      {
        id: "gpt-6-astra",
        displayName: "GPT-6-Astra",
        isDefault: true,
        serviceTiers: [
          { id: "priority", name: "Fast" },
          { id: "ultrafast", name: "Ultrafast" },
        ],
        supportedReasoningEfforts: [{ reasoningEffort: "low" }, { reasoningEffort: "medium" }],
      },
    ],
    fetched_at: 1_700_000_000,
    stale: false,
    error: null,
  },
];

function readMaster(): Record<string, Record<string, unknown>> {
  return JSON.parse(localStorage.getItem(DEFAULTS_KEY) ?? "{}");
}

async function pickOption(triggerTestId: string, optionName: string) {
  fireEvent.click(screen.getByTestId(triggerTestId));
  fireEvent.click(await screen.findByRole("option", { name: optionName }));
}

beforeEach(() => {
  localStorage.clear();
  mocks.hosts = [HOST];
  mocks.catalogRows = CATALOG_ROWS;
  mocks.listCatalogs.mockReset().mockResolvedValue(mocks.catalogRows);
  mocks.sync.mockReset().mockResolvedValue(mocks.catalogRows);
  mocks.queuePatch.mockReset();
  mocks.customAgents = [];
  mocks.installed = [];
  mocks.server = [];
  mocks.registryItems = [];
  mocks.legacyProducts = {};
  mocks.suppressedNames = new Set();
  mocks.catalogComplete = true;
  mocks.rawCatalog = [];
  mocks.pinnedAgents = [];
  mocks.capabilities = {};
  mocks.agentControls = null;
  mocks.saveAgentControls.mockReset().mockResolvedValue(undefined);
  mocks.resetAgentControls.mockReset().mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("CallingDefaultsSection", () => {
  it("re-reads the catalog when sync finishes during its first fetch", async () => {
    let finishInitial!: (rows: Record<string, unknown>[]) => void;
    mocks.listCatalogs.mockImplementationOnce(
      () =>
        new Promise<Record<string, unknown>[]>((resolve) => {
          finishInitial = resolve;
        }),
    );
    render(<CallingDefaultsSection />);
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByTestId("calling-defaults-sync"));
    await screen.findByText(/^Last sync/);
    expect(mocks.listCatalogs).toHaveBeenCalledTimes(2);
    finishInitial([]);
  });

  it("links separately installed agents to their own settings without adding harness defaults", async () => {
    mocks.hosts = [
      { ...HOST, configured_harnesses: { ...HOST.configured_harnesses, "devin-acp": true } },
    ];
    mocks.installed = [
      {
        id: "agent-custom",
        name: "Release assistant",
        harness: "devin-acp",
        integration_mode: "native-server",
      },
    ];
    writeAgentBadgePreferences({
      version: 1,
      enabled: true,
      entries: { "agent-custom": { label: "RA", borderColor: "#16a34a", textColor: "theme" } },
    });
    render(<CallingDefaultsSection />);
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());
    expect(screen.getByRole("link", { name: "Release assistant details" })).toHaveAttribute(
      "href",
      "/settings/agents/custom/agent-custom",
    );
    const installed = within(screen.getByRole("link", { name: "Release assistant details" }));
    expect(installed.getByTestId("agent-name-badge")).toHaveTextContent("RA");
    expect(installed.queryByTestId("agent-name-mark")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Select cells" }));
    expect(screen.queryByRole("button", { name: /Select Release assistant/ })).toBeNull();
  });

  it("keeps separately managed agents with the same name as a seeded product", async () => {
    mocks.hosts = [
      { ...HOST, configured_harnesses: { ...HOST.configured_harnesses, "acp:hermes-fn": true } },
    ];
    mocks.legacyProducts = {
      "8001677c98097148edfa65fb5c334189": {
        key: "8001677c98097148edfa65fb5c334189",
        label: "Hermes-fn",
        name: "hermes-fn",
        section: "acp",
        harness: "acp:hermes-fn",
        description: null,
        source: "builtin",
        deployed: true,
      },
    };
    mocks.installed = [
      { id: "dup-claude", name: "claude-native-ui", harness: "claude-native" },
      { id: "dup-claude-fork", name: "claude-native-ui (fork a1b2)", harness: "claude-native" },
      { id: "dup-hermes", name: "hermes-fn", harness: "acp:hermes-fn" },
      { id: "keep-custom", name: "My helper", harness: "claude-native" },
    ];
    mocks.customAgents = [
      {
        id: "ca_hermes",
        name: "hermes-fn",
        description: null,
        harness: "acp:hermes-fn",
        model: null,
        version: 1,
        created_at: 0,
        updated_at: null,
        members: null,
      },
    ];
    render(<CallingDefaultsSection />);
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());
    expect(screen.getByRole("link", { name: "claude-native-ui details" })).toHaveAttribute(
      "href",
      "/settings/agents/custom/dup-claude",
    );
    expect(
      screen
        .getAllByRole("link", { name: "hermes-fn details" })
        .map((link) => link.getAttribute("href")),
    ).toEqual(["/settings/agents/custom/ca_hermes", "/settings/agents/custom/dup-hermes"]);
    expect(screen.getByRole("link", { name: "My helper details" })).toHaveAttribute(
      "href",
      "/settings/agents/custom/keep-custom",
    );
  });

  it("keeps picker visibility read-only when an installed and a library agent share a name", () => {
    const installed = mocks.agents[0];
    mocks.customAgents = [
      {
        id: "ca_same_name",
        name: installed.name,
        description: null,
        harness: installed.harness,
        model: null,
        version: 1,
        created_at: 0,
        updated_at: null,
        members: null,
      },
    ];
    render(
      <InstalledAgentPreferences agentId={installed.id} name={installed.name} harness={null} />,
    );
    expect(screen.getByText("Show in agent pickers")).toBeVisible();
    expect(screen.getByText("Shown")).toBeVisible();
    expect(screen.queryByRole("switch", { name: "Show in agent pickers" })).toBeNull();
  });

  it("keeps picker visibility read-only when a per-host default restores a same-name agent", () => {
    const installed = mocks.agents[0];
    const other = { ...installed, id: "older-installed" };
    mocks.pinnedAgents = [other];
    setProjectHostAgent("host-1", other.id);
    render(
      <InstalledAgentPreferences agentId={installed.id} name={installed.name} harness={null} />,
    );
    expect(screen.getByText("Shown")).toBeVisible();
    expect(screen.queryByRole("switch", { name: "Show in agent pickers" })).toBeNull();
  });

  it("keeps picker visibility read-only when an owned source is incomplete", () => {
    const installed = mocks.agents[0];
    mocks.catalogComplete = false;
    render(
      <InstalledAgentPreferences agentId={installed.id} name={installed.name} harness={null} />,
    );
    expect(screen.getByText("Shown")).toBeVisible();
    expect(screen.queryByRole("switch", { name: "Show in agent pickers" })).toBeNull();
  });

  it("uses recovered same-name catalog entries even before the merged picker cache refreshes", () => {
    const installed = mocks.agents[0];
    mocks.rawCatalog = [{ ...installed, id: "recovered-agent" }];
    render(
      <InstalledAgentPreferences agentId={installed.id} name={installed.name} harness={null} />,
    );
    expect(screen.getByText("Shown")).toBeVisible();
    expect(screen.queryByRole("switch", { name: "Show in agent pickers" })).toBeNull();
  });

  it("shows ag-acp beside AG with ACP permission options and badge id", async () => {
    mocks.legacyProducts = {
      "58137a60fc3308392a40de7d8dbc55d8": {
        key: "58137a60fc3308392a40de7d8dbc55d8",
        label: "AG ACP",
        name: "ag-acp",
        section: "acp",
        harness: "ag-acp",
        description: null,
        source: "builtin",
        deployed: true,
      },
    };
    mocks.hosts = [
      {
        ...HOST,
        configured_harnesses: {
          "antigravity-native": true,
          "ag-acp": true,
          "codex-native": true,
        },
      },
    ];
    mocks.capabilities = {
      "antigravity-native": {
        label: "AG",
        integration_mode: "native-tui",
        calling_defaults: { model_options: true, inherits_from: null },
      },
      "ag-acp": {
        label: "AG ACP",
        integration_mode: "acp-subprocess",
        calling_defaults: { model_options: true, inherits_from: null },
      },
      "codex-native": {
        label: "Codex",
        integration_mode: "native-tui",
        calling_defaults: { model_options: true, inherits_from: null },
      },
    };
    mocks.listCatalogs.mockResolvedValue([
      {
        host_id: "host-a",
        harness: "ag-acp",
        fetched_at: 1,
        stale: false,
        error: null,
        models: [{ id: "gemini-4-neon", isDefault: true }],
        permission_options: [
          { value: "default", label: "Default", concept: "manual" },
          { value: "auto_edit", label: "Auto Edit", concept: "edit-automatic" },
        ],
      },
    ]);
    render(<CallingDefaultsSection />);
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());
    const detailLinks = screen
      .getAllByRole("link", { name: /details$/ })
      .map((link) => link.getAttribute("aria-label"));
    expect(detailLinks.indexOf("AG ACP details")).toBe(detailLinks.indexOf("AG details") + 1);
    expect(screen.getByRole("link", { name: "AG ACP details" })).toHaveAttribute(
      "href",
      "/settings/agents/ag-acp?host=host-a",
    );
    fireEvent.click(screen.getByRole("radio", { name: "Permission" }));
    fireEvent.click(screen.getByTestId("layered-cell-ag-acp-host-a"));
    fireEvent.click(screen.getByRole("combobox", { name: "Permission" }));
    expect(await screen.findByRole("option", { name: "Auto Edit" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Auto Edit" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(readMaster()["host-a"]["ag-acp"]).toEqual({ permission: "auto_edit" });
  });

  it("keeps the selected setting and page when returning from an installed agent", async () => {
    mocks.installed = [
      ...Array.from({ length: 20 }, (_, index) => ({
        id: `owned-${index}`,
        name: `Release helper ${index}`,
        harness: "codex-native",
      })),
      { id: "agent-next", name: "Release assistant", harness: "codex-native" },
    ];
    render(<App />, "/settings/agents");
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("radio", { name: "Thinking" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Search agents" }), {
      target: { value: "Release" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("link", { name: "Release assistant details" }));
    expect(screen.queryByRole("radio", { name: "Thinking" })).toBeNull();
    fireEvent.click(await screen.findByRole("link", { name: "Return to table" }));
    expect(screen.getByRole("radio", { name: "Thinking" })).toBeChecked();
    expect(screen.getByRole("link", { name: "Release assistant details" })).toBeVisible();
    expect(screen.getByText("Page 2")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Search agents" })).toHaveValue("Release");
  });

  it("pages server rows 20/20/5 and looks across all sources with one search", () => {
    mocks.server = Array.from({ length: 45 }, (_, index) => ({
      id: `server-${index}`,
      name: `server-${index}`,
      display_name: `Server agent ${index + 1}`,
      harness: "codex-native",
      description: null,
    }));
    mocks.customAgents = [
      {
        id: "ca_searchable",
        name: "Library agent",
        description: "Unique description",
        harness: "codex-native",
        model: null,
        version: 1,
        created_at: 0,
        updated_at: null,
        members: null,
      },
    ];
    mocks.installed = [{ id: "server-0", name: "Server agent 1", harness: "codex-native" }];
    render(<CallingDefaultsSection />);
    expect(screen.getAllByRole("textbox", { name: "Search agents" })).toHaveLength(1);
    expect(screen.getAllByRole("link", { name: "Create custom agent" })).toHaveLength(1);
    expect(screen.getAllByRole("link", { name: "Server agent 1 details" })).toHaveLength(1);
    mocks.installed.length = 0;
    cleanup();
    render(<CallingDefaultsSection />);
    const serverLinks = () => screen.getAllByRole("link", { name: /^Server agent \d+ details$/ });
    expect(serverLinks()).toHaveLength(20);
    const search = screen.getByRole("textbox", { name: "Search agents" });
    fireEvent.change(search, { target: { value: "Server agent 45" } });
    expect(serverLinks()).toHaveLength(1);
    expect(serverLinks()[0]).toHaveAttribute("href", "/settings/agents/custom/server-44");
    fireEvent.change(search, { target: { value: "" } });
    const next = within(screen.getByRole("navigation", { name: "Server agents pages" })).getByRole(
      "button",
      { name: "Next" },
    );
    fireEvent.click(next);
    expect(serverLinks()).toHaveLength(20);
    fireEvent.click(next);
    expect(serverLinks()).toHaveLength(5);
    fireEvent.change(screen.getByRole("textbox", { name: "Search agents" }), {
      target: { value: "Unique description" },
    });
    expect(screen.getByRole("link", { name: "Library agent details" })).toBeVisible();
  });

  it("keeps host aliases out and directs an ACP row to the host that reported it", async () => {
    mocks.hosts = [
      { ...HOST, configured_harnesses: { "claude-sdk": true, claude: true } },
      { ...HOST, host_id: "host-b", configured_harnesses: { "acp:example": true } },
    ];
    render(<CallingDefaultsSection />);
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());
    expect(screen.getAllByRole("link", { name: /Claude.*details/ })).toHaveLength(1);
    expect(screen.queryByRole("link", { name: /^claude details$/i })).toBeNull();
    expect(screen.getByRole("link", { name: "ACP · example details" })).toHaveAttribute(
      "href",
      "/settings/agents/acp%3Aexample?host=host-b",
    );
  });

  it("shows every configured ACP row and saves advertised thinking choices", async () => {
    mocks.hosts = [{ ...HOST, configured_harnesses: { "acp:neutral": true } }];
    mocks.listCatalogs.mockResolvedValue([
      {
        host_id: "host-a",
        harness: "acp:neutral",
        fetched_at: 1,
        stale: false,
        error: null,
        models: [{ id: "model-a", isDefault: true, efforts: ["quick", "deliberate"] }],
      },
    ]);
    render(<CallingDefaultsSection />);
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("radio", { name: "Thinking" }));
    fireEvent.click(screen.getByTestId("layered-cell-acp:neutral-host-a"));
    fireEvent.click(screen.getByRole("combobox", { name: "Thinking" }));
    expect(await screen.findByRole("option", { name: /deliberate/i })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "High" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: /deliberate/i }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(readMaster()["host-a"]["acp:neutral"]).toEqual({ effort: "deliberate" });
  });
  it("hides a thinking editor when the selected ACP model has no choices", async () => {
    localStorage.setItem(
      DEFAULTS_KEY,
      JSON.stringify({ "host-a": { "acp:neutral": { model: "model-b", effort: "high" } } }),
    );
    mocks.listCatalogs.mockResolvedValue([
      {
        host_id: "host-a",
        harness: "acp:neutral",
        fetched_at: 1,
        stale: false,
        error: null,
        models: [{ id: "model-b", isDefault: true, efforts: [] }],
      },
    ]);
    render(<CallingDefaultsSection />);
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("radio", { name: "Thinking" }));
    expect(screen.queryByTestId("layered-cell-acp:neutral-host-a")).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Thinking" })).not.toBeInTheDocument();
  });
  it("offers library agents only when all member targets are ready", async () => {
    const member = {
      name: "Lead",
      description: null,
      harness: "claude-native",
      model: null,
      reasoning_effort: null,
      lead: true,
      host_id: "host-b",
    };
    const saved = {
      id: "ca_ready",
      name: "Review team",
      description: null,
      harness: null,
      model: null,
      members: [member],
      version: 1,
      created_at: 1,
      updated_at: null,
    };
    mocks.customAgents = [
      saved,
      {
        ...saved,
        id: "ca_missing",
        name: "Missing host",
        members: [{ ...member, host_id: "missing" }],
      },
    ];
    mocks.hosts = [HOST, { ...HOST, host_id: "host-b", name: "Beta" }];
    render(<CallingDefaultsSection />);
    fireEvent.click(screen.getByTestId("new-project-agent"));
    expect(await screen.findByRole("option", { name: "Review team" })).toBeVisible();
    expect(screen.queryByRole("option", { name: "Missing host" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Review team" }));
    expect(mocks.queuePatch).toHaveBeenCalledWith("project_host_agents", { "host-a": "ca_ready" });
  });
  it("edits the new-project agent per host without changing harness defaults", async () => {
    mocks.hosts = [HOST, { ...HOST, host_id: "host-b", name: "Beta" }];
    localStorage.setItem(
      DEFAULTS_KEY,
      JSON.stringify({ "host-a": { "codex-native": { model: "saved" } } }),
    );
    render(<CallingDefaultsSection />);
    await pickOption("new-project-agent", "Claude Code");
    expect(mocks.queuePatch).toHaveBeenCalledWith("project_host_agents", {
      "host-a": "agent-claude",
    });
    expect(readMaster()["host-a"]["codex-native"]).toEqual({ model: "saved" });
    fireEvent.click(screen.getByTestId("calling-defaults-host-host-b"));
    expect(screen.getByTestId("new-project-agent")).toHaveTextContent("No template");
    await pickOption("new-project-agent", "Claude Code");
    expect(JSON.parse(localStorage.getItem("omnigent:project-host-agents")!)).toEqual({
      "host-a": "agent-claude",
      "host-b": "agent-claude",
    });
    await pickOption("new-project-agent", "No template");
    expect(mocks.queuePatch).toHaveBeenLastCalledWith("project_host_agents", { "host-b": null });
  });
  it("keeps a saved offline host editable without adding a harness row", async () => {
    mocks.hosts = [{ ...HOST, status: "offline" }];
    localStorage.setItem(DEFAULTS_KEY, JSON.stringify({ "host-a": { "codex-native": {} } }));
    render(<CallingDefaultsSection />);
    await screen.findByText(/^Last sync/);
    expect(screen.getByTestId("calling-defaults-host-host-a")).toHaveTextContent("offline");
    fireEvent.click(screen.getByRole("radio", { name: "Model" }));
    fireEvent.click(screen.getByTestId("layered-cell-codex-native-host-a"));
    fireEvent.click(screen.getByRole("combobox", { name: "Model" }));
    fireEvent.click(await screen.findByRole("option", { name: "GPT-6-Astra" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(readMaster()["host-a"]["codex-native"]).toEqual({ model: "gpt-6-astra" });
    expect(screen.queryByTestId("calling-defaults-add-row")).not.toBeInTheDocument();
  });
  it("keeps saved full access on the agent and lets a cleared SDK cell follow Native", async () => {
    mocks.hosts = [
      { ...HOST, configured_harnesses: { ...HOST.configured_harnesses, "pi-native": true } },
    ];
    localStorage.setItem(
      DEFAULTS_KEY,
      JSON.stringify({
        "host-a": {
          codex: { permission: "approve-for-me" },
          "codex-native": { permission: "read-only" },
          "pi-native": { permission: "full" },
        },
      }),
    );
    render(<CallingDefaultsSection />);
    await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("radio", { name: "Permission" }));
    expect(screen.getByTestId("layered-cell-pi-native-host-a")).toHaveTextContent("Full access");
    fireEvent.click(screen.getByTestId("layered-cell-codex-host-a"));
    fireEvent.click(screen.getByRole("button", { name: "Use inherited" }));
    expect(screen.getByTestId("layered-cell-codex-host-a")).toHaveTextContent("Follows Codex");
    expect(readMaster()["host-a"].codex).toEqual({});
  });
  it.each(["claude-native", "claude-sdk"])(
    "edits %s speed through the same layered table",
    async (harness) => {
      localStorage.setItem(
        DEFAULTS_KEY,
        JSON.stringify({ "host-a": { [harness]: { speed: "fast" } } }),
      );
      render(<CallingDefaultsSection />);
      fireEvent.click(screen.getByRole("radio", { name: "Speed" }));
      expect(screen.getByTestId(`layered-cell-${harness}-host-a`)).toHaveTextContent("Fast");
      fireEvent.click(screen.getByTestId(`layered-cell-${harness}-host-a`));
      fireEvent.focus(screen.getByRole("button", { name: "About Claude fast mode" }));
      expect(await screen.findByRole("tooltip")).toHaveTextContent("usage credits");
      fireEvent.blur(screen.getByRole("button", { name: "About Claude fast mode" }));
      fireEvent.click(screen.getByRole("combobox", { name: "Speed" }));
      fireEvent.click(await screen.findByRole("option", { name: "Standard" }));
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      expect(readMaster()["host-a"][harness]).toEqual({ speed: "standard" });
      fireEvent.click(await screen.findByRole("button", { name: "Undo" }));
      expect(readMaster()["host-a"][harness]).toEqual({ speed: "fast" });
    },
  );

  it("starts carry-over off and writes enabled when toggled", async () => {
    render(<CallingDefaultsSection />);

    const toggle = screen.getByTestId("calling-defaults-carry-over");
    expect(toggle).toHaveAttribute("aria-checked", "false");

    fireEvent.click(toggle);
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
    expect(JSON.parse(localStorage.getItem(LAST_KEY)!)).toEqual({ enabled: true });
    expect(mocks.queuePatch).toHaveBeenCalledWith("calling_last", { enabled: true });
  });
});

it("adds a plugin declared setting and saves its mode", async () => {
  mocks.hosts = [{ ...HOST, configured_harnesses: { custom: true } }];
  mocks.capabilities = {
    custom: {
      calling_defaults: { model_options: false, inherits_from: null },
      session_modes: {
        permission: {
          handler: "plugin-review",
          options: [
            {
              value: "review",
              label: "Review",
              concept: "manual",
              contexts: ["default", "create"],
            },
          ],
        },
        speed: null,
      },
    },
  };
  render(<CallingDefaultsSection />);
  fireEvent.click(screen.getByRole("radio", { name: "Permission" }));
  fireEvent.click(screen.getByTestId("layered-cell-custom-host-a"));
  fireEvent.click(screen.getByRole("combobox", { name: "Permission" }));
  fireEvent.click(await screen.findByRole("option", { name: "Review" }));
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(readMaster()["host-a"].custom).toEqual({ permission: "review" });
  fireEvent.click(screen.getByRole("radio", { name: "Model" }));
  expect(screen.queryByTestId("layered-cell-custom-host-a")).not.toBeInTheDocument();
});

it("lists every installed agent without a default in the main table across tabs and folds only agents installed nowhere", async () => {
  mocks.hosts = [
    {
      ...HOST,
      host_id: "host-win",
      name: "Workstation Win",
      platform: "win32",
      configured_harnesses: {
        "claude-sdk": true,
        codex: true,
        copilot: false,
        "ag-acp": false,
        "devin-native": false,
      },
    },
    {
      ...HOST,
      host_id: "host-mac",
      name: "Workstation Mac",
      platform: "darwin",
      configured_harnesses: {
        "claude-native": true,
        "claude-sdk": true,
        "codex-native": true,
        codex: true,
        "antigravity-native": true,
        "ag-acp": true,
        copilot: true,
        "devin-native": "binary-missing",
      },
    },
  ];
  mocks.capabilities = {
    "claude-native": {
      label: "Claude Code",
      integration_mode: "native-tui",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    "claude-sdk": {
      label: "Claude SDK",
      integration_mode: "sdk-in-process",
      calling_defaults: { model_options: true, inherits_from: "claude-native" },
    },
    "codex-native": {
      label: "Codex",
      integration_mode: "native-tui",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    codex: {
      label: "Codex SDK",
      integration_mode: "sdk-in-process",
      calling_defaults: { model_options: true, inherits_from: "codex-native" },
    },
    "antigravity-native": {
      label: "AG",
      integration_mode: "native-tui",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    "ag-acp": {
      label: "AG ACP",
      integration_mode: "acp-subprocess",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    copilot: {
      label: "Copilot",
      integration_mode: "sdk-in-process",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    "devin-native": {
      label: "Devin",
      integration_mode: "native-tui",
      calling_defaults: { model_options: true, inherits_from: null },
    },
  };
  localStorage.setItem(
    DEFAULTS_KEY,
    JSON.stringify({ "host-mac": { "claude-native": { model: "claude-opus" } } }),
  );
  render(<CallingDefaultsSection />);
  await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());

  for (const tab of ["Model", "Thinking", "Permission", "Prompt", "Provider", "Speed"]) {
    fireEvent.click(screen.getByRole("radio", { name: tab }));
    for (const installedLabel of ["Claude Code", "Claude SDK", "AG", "AG ACP", "Copilot"]) {
      expect(screen.getByRole("link", { name: `${installedLabel} details` })).toBeVisible();
    }
    expect(screen.queryByRole("link", { name: "Devin details" })).toBeNull();
    expect(screen.getByRole("button", { name: "Not installed (1)" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  }
});

it("omits deployment-suppressed harnesses from Not installed and keeps folded row headers read-only", async () => {
  mocks.suppressedNames = new Set(["devin-native-ui"]);
  mocks.hosts = [
    {
      ...HOST,
      configured_harnesses: {
        "claude-native": true,
        "codex-native": "binary-missing",
        "devin-native": "binary-missing",
      },
    },
  ];
  mocks.capabilities = {
    "claude-native": {
      label: "Claude Code",
      integration_mode: "native-tui",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    "codex-native": {
      label: "Codex",
      integration_mode: "native-tui",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    "devin-native": {
      label: "Devin",
      integration_mode: "native-tui",
      calling_defaults: { model_options: true, inherits_from: null },
    },
  };
  render(<CallingDefaultsSection />);
  await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());

  const fold = screen.getByRole("button", { name: "Not installed (1)" });
  fireEvent.click(fold);
  expect(screen.getByRole("link", { name: "Codex details" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Edit Codex" })).toBeNull();
  expect(screen.queryByText("Devin")).toBeNull();
  expect(screen.queryByRole("link", { name: "Devin details" })).toBeNull();
});

it("folds bare acp, unconfigured SDK harnesses, and unconfigured installed agents without hiding them", async () => {
  mocks.hosts = [
    {
      ...HOST,
      host_id: "host-mac",
      name: "Mac Studio",
      platform: "darwin",
      configured_harnesses: {
        "claude-native": true,
        acp: true,
        "acp:hermes-fn": true,
        "openai-agents": "needs-auth",
        "acp:ag-hds": false,
      },
    },
    {
      ...HOST,
      host_id: "host-win",
      name: "Windows Box",
      platform: "win32",
      configured_harnesses: {
        acp: false,
        "openai-agents": "needs-auth",
      },
    },
  ];
  mocks.capabilities = {
    "claude-native": {
      label: "Claude Code",
      integration_mode: "native-tui",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    acp: {
      label: "ACP",
      integration_mode: "acp-subprocess",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    "acp:hermes-fn": {
      label: "Hermes-fn",
      integration_mode: "acp-subprocess",
      calling_defaults: { model_options: true, inherits_from: null },
    },
    "openai-agents": {
      label: "OpenAI Agents SDK",
      integration_mode: "sdk-in-process",
      calling_defaults: { model_options: true, inherits_from: null },
    },
  };
  mocks.installed = [
    { id: "ag-active", name: "Active helper", harness: "claude-native" },
    { id: "ag-unconfigured", name: "Ag-hds", harness: "acp:ag-hds" },
  ];
  render(<CallingDefaultsSection />);
  await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());

  // Configured on >=1 host stays visible on top (even when Windows shows "Not on Windows").
  expect(screen.getByRole("link", { name: "Claude Code details" })).toBeVisible();
  expect(screen.getByRole("link", { name: "ACP · hermes-fn details" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Active helper details" })).toBeVisible();
  expect(screen.getByText("Not on Windows")).toBeVisible();

  // Bare "acp", needs-auth SDK, unconfigured ACP slug, and unconfigured custom agent fold instead of hiding invisibly.
  expect(screen.queryByRole("link", { name: "ACP details" })).toBeNull();
  expect(screen.queryByRole("link", { name: "ACP · ag-hds details" })).toBeNull();
  expect(screen.queryByRole("link", { name: "OpenAI Agents SDK details" })).toBeNull();
  expect(screen.queryByRole("link", { name: "Ag-hds details" })).toBeNull();

  const toggle = screen.getByRole("button", { name: "Not installed (4)" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("link", { name: "ACP details" })).toBeVisible();
  expect(screen.getByRole("link", { name: "ACP · ag-hds details" })).toBeVisible();
  expect(screen.getByRole("link", { name: "OpenAI Agents SDK details" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Ag-hds details" })).toBeVisible();
});

it("shows unreadable banner and opens model names sheet from the Model tab", async () => {
  mocks.agentControls = {
    version: 1,
    unreadable: true,
    warnings: ["corrupt"],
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
        model_map: {},
        model_customized: false,
      },
    },
  };
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrap = (node: ReactElement) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>
  );
  const { rerender } = renderComponent(wrap(<CallingDefaultsSection />));
  await waitFor(() => expect(mocks.listCatalogs).toHaveBeenCalled());

  fireEvent.click(screen.getByRole("radio", { name: "Model" }));
  expect(screen.getByTestId("agent-controls-unreadable-banner")).toHaveTextContent(
    "Saved controls can't be read. Built-in defaults are active.",
  );
  fireEvent.click(screen.getByTestId("agent-controls-reset-unreadable"));
  await waitFor(() => expect(mocks.resetAgentControls).toHaveBeenCalledTimes(1));

  mocks.agentControls = {
    ...mocks.agentControls,
    unreadable: false,
    warnings: [],
    document: {
      version: 1,
      agents: { "codex-native": { model: { map: { "claude-opus": "gpt-6-astra" } } } },
    },
    agents: {
      "codex-native": {
        ...mocks.agentControls.agents["codex-native"]!,
        model_map: { "claude-opus": "gpt-6-astra" },
        model_customized: true,
      },
    },
  };
  rerender(wrap(<CallingDefaultsSection />));

  expect(screen.getByTestId("agent-models-customised-codex-native")).toBeVisible();
  fireEvent.click(screen.getByTestId("edit-agent-models-codex-native"));
  expect(await screen.findByTestId("agent-model-editor-sheet")).toBeInTheDocument();
  expect(screen.getByText("Codex · model names")).toBeInTheDocument();
});
