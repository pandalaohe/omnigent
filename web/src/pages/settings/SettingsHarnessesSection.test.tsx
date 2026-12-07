// Integration tests for Settings → Harnesses: real per-host readiness
// derivation (harnessReadinessOnHost runs unmocked) driving the card status,
// Set-up affordance, Installed filter, and the details page. The host query, the
// host inventory, and the heavy composer/dialog imports are mocked so it renders
// without a backend.

import { act, cleanup, fireEvent, render, screen, within, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { TooltipProvider } from "@/components/ui/tooltip";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { SkillContent } from "@/hooks/useSkillContent";
import type { HarnessInventory, HostMcpServer } from "@/hooks/useHarnessInventory";
import { toast } from "sonner";
import { ApiError } from "@/lib/sessionsApi";
import type { HarnessStartup, Host } from "@/hooks/useHosts";
import { HarnessSessionPickerSettings, SettingsHarnessesSection } from "./SettingsHarnessesSection";
import type { RegistryItem } from "@/hooks/useAgentRegistry";
import { AgentDefaultsTable } from "@/components/AgentDefaultsTable";
import { readAgentBadgePreferences, writeAgentBadgePreferences } from "@/lib/agentBadgePreferences";
import {
  HARNESS_PLUGIN_ENTRIES,
  HARNESS_SKILL_ENTRIES,
  MCP_SERVER_LIST_ENTRIES,
} from "./search/catalog/harnesses";
import { settingsItemPath } from "./search/settingsControl";
import { useSettingsOverlayParts } from "./search/settingsOwnership";
import { SETTINGS_HIGHLIGHT_ATTRIBUTE } from "./search/settingsReveal";

vi.mock("@/components/CallingDefaultsSection", () => ({
  CallingDefaultsSection: () => <div data-testid="calling-defaults-section">Master defaults</div>,
}));

const registryData = vi.hoisted(() => ({
  items: [] as RegistryItem[],
  legacyProducts: {} as Record<string, RegistryItem>,
}));
vi.mock("@/hooks/useAgentRegistry", async (original) => ({
  ...(await original<Record<string, unknown>>()),
  useAgentRegistry: () => ({ ...registryData, isLoading: false, isError: false }),
}));
vi.mock("@/hooks/useAvailableAgents", async (original) => ({
  ...(await original<Record<string, unknown>>()),
  useAvailableAgents: () => ({ data: [] }),
}));
vi.mock("@/lib/agentLabels", async (original) => ({
  ...(await original<Record<string, unknown>>()),
  useHarnessCapabilities: () => ({}),
}));
vi.mock("@/components/AgentContextTable", () => ({ AgentPromptCard: () => null }));

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));

let curatedOut: ReadonlySet<string> = new Set();
vi.mock("@/hooks/useCuratedOutHarnesses", () => ({
  useCuratedOutHarnesses: () => curatedOut,
}));

const setEnabled = vi.hoisted(() => vi.fn());
vi.mock("@/lib/mcpServerEnabledApi", () => ({ setMcpServerEnabled: setEnabled }));
let pluginMetadataRequested = false;
const CONTENT: SkillContent = {
  name: "review",
  description: "Review diffs.",
  content:
    "## Instructions\nRead the diff.\n[guide](./GUIDE.md) [docs](https://example.test/docs)\n![private image](https://example.test/pixel)\n<script>secret()</script>",
  truncated: false,
};
let contentQuery: { data?: SkillContent; error?: unknown; isPending: boolean } = {
  data: CONTENT,
  isPending: false,
};
let contentLookup: [string, string, string] | null = null;
let contentSource: string | undefined;
vi.mock("@/hooks/useSkillContent", () => ({
  useSkillContent: (
    hostId: string,
    harness: string,
    name: string,
    { sourceId }: { sourceId?: string },
  ) => {
    contentLookup = [hostId, harness, name];
    contentSource = sourceId;
    return contentQuery;
  },
}));
let mcpResult: {
  data?: {
    tools: { name: string; description: string | null }[];
    connection: string;
    truncated: boolean;
  };
  error?: unknown;
  isPending: boolean;
} = {
  data: {
    tools: [{ name: "read_docs", description: "Read documentation" }],
    connection: "connected",
    truncated: false,
  },
  isPending: false,
};
let mcpLookups: [string, string, string, string | undefined, boolean][] = [];
let mcpSources: (string | undefined)[] = [];
vi.mock("@/hooks/useMcpServerTools", () => ({
  useMcpServerTools: (
    host: string,
    harness: string,
    server: string,
    plugin: string | undefined,
    { enabled, sourceId }: { enabled: boolean; sourceId?: string },
  ) => {
    mcpLookups.push([host, harness, server, plugin, enabled]);
    if (enabled) mcpSources.push(sourceId);
    return enabled ? mcpResult : { isPending: true };
  },
}));
const STARTUP: HarnessStartup = {
  command: "claude",
  resolved_path: "/opt/bin/claude",
  command_source: "config",
  arg_count: 4,
  args: ["--model", "opus", "--api-key", "synthetic-secret"],
  configured_command: "claude",
  configured_args: ["--model", "opus", "--api-key", "synthetic-secret"],
  environment: { inherit: true, variables: {}, unset: [] },
};
let startupData = STARTUP;
let startupError: ApiError | null = null;
const startupCalls = vi.fn();
const accountRefreshCalls = vi.fn();
const hostsCalls = vi.fn();
let hosts: Host[] = [];
let hostsPending = false;
vi.mock("@/hooks/useHosts", async (importActual) => ({
  ...(await importActual()),
  useHosts: (options?: unknown) => {
    hostsCalls(options);
    return useQuery({
      queryKey: hostsPending ? ["hosts", "pending"] : ["hosts", { includeSandbox: false }],
      queryFn: () => (hostsPending ? new Promise<Host[]>(() => {}) : Promise.resolve(hosts)),
      initialData: hostsPending ? undefined : hosts,
    });
  },
  useHarnessStartup: (hostId: string, harness: string) => {
    startupCalls(hostId, harness);
    return { data: startupError ? undefined : startupData, error: startupError, isPending: false };
  },
  useRefreshHarnessAccounts: (hostId: string | null, enabled: boolean) => {
    accountRefreshCalls(hostId, enabled);
    return { data: undefined, isPending: false };
  },
}));

// Claude has two MCP servers (one from the toolkit plugin), a skill, and that
// plugin; the Codex entries must not leak into Claude's tabs.
const INVENTORY: HarnessInventory = {
  status: "ready",
  unavailable: [],
  mcpUnsupported: false,
  isEmpty: false,
  context: {
    credentials: [],
    mcps: [
      { id: "claude:github", name: "github", harness: "claude" },
      {
        id: "claude:plugin:toolkit:linear",
        name: "linear",
        harness: "claude",
        detail: "toolkit plugin",
        plugin: "toolkit",
      },
      { id: "codex:docs", name: "docs", harness: "codex" },
    ],
    skills: [
      { id: "claude:review", name: "review", harness: "claude", description: "Review diffs." },
      { id: "codex:fix", name: "fix", harness: "codex", description: "" },
    ],
    plugins: [
      { id: "claude:toolkit", name: "toolkit", harness: "claude", skills: ["lint", "ship"] },
    ],
  },
};
let inventory: HarnessInventory = INVENTORY;
let inventoryFamilies: readonly string[] | undefined;
vi.mock("@/hooks/useHarnessInventory", async (importActual) => ({
  ...(await importActual()),
  useHarnessInventory: (
    _host: Host,
    options: { includePluginMetadata: boolean; families?: readonly string[] },
  ) => {
    pluginMetadataRequested = options.includePluginMetadata;
    inventoryFamilies = options.families;
    return inventory;
  },
}));

// The "Set up" button is gated on the harness_install feature (like New Chat),
// so drive that flag through the server-info mock.
let harnessInstall = true;
let databricksFeatures = true;
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({
    databricks_features: databricksFeatures,
    features: { harness_install: harnessInstall },
    installable_harnesses: [
      "claude-native",
      "codex-native",
      "opencode-native",
      "pi-native",
      "qwen-native",
    ],
  }),
}));

// The real ComposerAgentIcon pulls in the whole composer; stub it to a marker.
vi.mock("@/shell/NewChatDialog", () => ({
  ComposerAgentIcon: () => <span data-testid="agent-icon" />,
}));

const fixDialogProps = vi.fn();
vi.mock("./HarnessFixDialog", () => ({
  HarnessFixDialog: (props: {
    open: boolean;
    mode: "reconfigure" | "update" | "install" | "switch";
    harness: string;
    host: Host;
    onFixed: (result: {
      configuredHarnesses: Record<string, boolean | string>;
      credentialKind?: "isaac" | "personal";
      gatewayInference?: Record<string, boolean> | null;
    }) => void;
  }) => {
    fixDialogProps(props);
    const parts = useSettingsOverlayParts();
    return props.open ? (
      <div
        data-testid="fix-dialog"
        data-harness={props.harness}
        data-host={props.host.host_id}
        data-mode={props.mode}
        {...parts.overlay()}
      >
        <button
          type="button"
          onClick={() =>
            props.onFixed({
              configuredHarnesses: { [props.harness]: true },
              credentialKind: "isaac",
              gatewayInference: { [props.harness]: true },
            })
          }
        >
          Complete fix
        </button>
      </div>
    ) : null;
  },
}));

/** Navigates the rendered router, as a search result picked while the page is open does. */
let navigateTo: (path: string) => void = () => {
  throw new Error("renderHarnesses hasn't rendered");
};
let goHistory: (delta: number) => void = () => {
  throw new Error("renderHarnesses hasn't rendered");
};
function NavigateProbe() {
  const navigate = useNavigate();
  navigateTo = (path) => void navigate(path);
  goHistory = (delta) => void navigate(delta);
  return null;
}

function renderHarnesses(harness?: string, search = "", base = "/settings/harnesses") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <MemoryRouter initialEntries={[`${base}${harness ? `/${harness}` : ""}${search}`]}>
          <SettingsHarnessesSection />
          <NavigateProbe />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  return queryClient;
}

// Radix Tabs activate on focus; jsdom's synthetic click doesn't move focus.
function selectTab(name: string) {
  const tab = screen.getByRole("tab", { name });
  fireEvent.focus(tab);
  fireEvent.click(tab);
}

const ONLINE: Host = {
  host_id: "h1",
  name: "my-laptop",
  owner: "me",
  status: "online",
  configured_harnesses: { "claude-native": true, "codex-native": "needs-auth" },
};

afterEach(() => {
  setEnabled.mockReset();
  contentQuery = { data: CONTENT, isPending: false };
  contentLookup = null;
  contentSource = undefined;
  mcpResult = {
    data: {
      tools: [{ name: "read_docs", description: "Read documentation" }],
      connection: "connected",
      truncated: false,
    },
    isPending: false,
  };
  mcpLookups = [];
  mcpSources = [];
  cleanup();
  hosts = [];
  inventory = INVENTORY;
  harnessInstall = true;
  databricksFeatures = true;
  fixDialogProps.mockReset();
  startupCalls.mockClear();
  accountRefreshCalls.mockClear();
  hostsCalls.mockClear();
  hostsPending = false;
  startupData = STARTUP;
  startupError = null;
  registryData.items = [];
  registryData.legacyProducts = {};
  localStorage.clear();
  curatedOut = new Set();
});

describe("Agent setup", () => {
  it("leaves out the harnesses the deployment curated out, even by direct link", () => {
    hosts = [ONLINE];
    curatedOut = new Set(["codex-native"]);
    renderHarnesses("codex-native");

    expect(screen.getByText("Agent not found.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Agents" })).toHaveAttribute(
      "href",
      "/settings/agents",
    );
    expect(startupCalls).not.toHaveBeenCalledWith("h1", "codex-native");
  });

  it.each([
    ["claude-native", "native-claude", "Claude Code"],
    ["pi-native", "native-pi", "Pi"],
    ["opencode-native", "native-opencode", "OpenCode"],
    ["kiro-native", "native-kiro", "Kiro"],
    ["qwen-native", "native-qwen", "Qwen"],
  ])("applies %s curation to the host-reported alias %s", (canonical, alias, title) => {
    hosts = [{ ...ONLINE, configured_harnesses: { [alias]: true } }];
    curatedOut = new Set([canonical]);
    renderHarnesses(alias, "", "/settings/agents");

    expect(screen.getByText("Agent not found.")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: title })).toBeNull();
    expect(startupCalls).not.toHaveBeenCalledWith("h1", alias);
  });

  it("requests accounts only on a capable online host with setup enabled", () => {
    hosts = [{ ...ONLINE, harness_accounts_supported: true }];
    renderHarnesses("claude-native");
    expect(accountRefreshCalls).toHaveBeenLastCalledWith("h1", true);
    cleanup();
    harnessInstall = false;
    renderHarnesses("claude-native");
    expect(accountRefreshCalls).toHaveBeenLastCalledWith("h1", false);
  });

  it("asks for a session's linked host even when it is a sandbox the picker hides", () => {
    hosts = [{ ...ONLINE, host_id: "sandbox_1", sandbox_provider: "example-sandbox" }];
    renderHarnesses("claude-native", "?host=sandbox_1&tab=settings");
    // fetchHosts keeps a sandbox host only when it is named as the source host.
    expect(hostsCalls).toHaveBeenCalledWith({ refetchOnFocus: true, sourceHostId: "sandbox_1" });
    expect(startupCalls).toHaveBeenCalledWith("sandbox_1", "claude-native");
    expect(screen.queryByText(/Connect an online host/)).toBeNull();
  });

  it("reads the shared hosts list when no host is linked", () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native");
    // `null` would key a separate cache entry from every other `useHosts()` caller.
    expect(hostsCalls).toHaveBeenCalled();
    for (const [options] of hostsCalls.mock.calls)
      expect((options as { sourceHostId?: unknown } | undefined)?.sourceHostId).toBeUndefined();
  });

  it("shows hosts loading rather than asking to connect one while the list loads", () => {
    hostsPending = true;
    renderHarnesses("claude-native", "?host=sandbox_1&tab=settings");
    expect(screen.getByText("Loading hosts…")).toBeTruthy();
    expect(screen.queryByTestId("harness-no-host")).toBeNull();
  });

  it.each(["pi-native", "codex-native"])(
    "says a CLI that missed its version check did not respond, not that it is outdated (%s)",
    (harness) => {
      hosts = [{ ...ONLINE, configured_harnesses: { [harness]: "cli-unresponsive" } }];
      renderHarnesses(harness, "?tab=settings");
      expect(screen.getByText(/CLI on my-laptop didn’t respond to a version check/)).toBeTruthy();
      expect(screen.queryByText(/out of date|isn’t set up/)).toBeNull();
      expect(
        screen.queryByRole("button", { name: /^(Update|Install|Reconfigure|Set up)$/ }),
      ).toBeNull();
      expect(screen.getByText("Not checked")).toBeTruthy();
      expect(screen.getByRole("heading", { name: "Startup configuration" })).toBeTruthy();
    },
  );

  it("preselects an encoded host link and retains its cached offline metadata", () => {
    hosts = [ONLINE, { ...ONLINE, host_id: "host & two", name: "Server", status: "offline" }];
    renderHarnesses("claude-native", "?host=host%20%26%20two");
    expect(screen.getByRole("radio", { name: "Server (offline)" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(startupCalls).not.toHaveBeenCalledWith("host & two", "claude-native");
    expect(screen.getByText("Connect Server to view startup settings.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "my-laptop" }));
    expect(startupCalls).toHaveBeenCalledWith("h1", "claude-native");
  });
});

it("retains the Session picker setting under the table", () => {
  render(
    <MemoryRouter>
      <HarnessSessionPickerSettings />
    </MemoryRouter>,
  );
  expect(screen.getByRole("switch", { name: "Hide unconfigured harnesses" })).toBeVisible();
});

describe("Harness fix dialog catalog rows", () => {
  it("is owned by the page's fix button that opens it", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "codex-native": "binary-missing" } }];
    renderHarnesses("codex-native");

    fireEvent.click(screen.getByRole("button", { name: "Install" }));

    expect(screen.getByTestId("fix-dialog")).toHaveAttribute(
      "data-settings-overlay-owner",
      "harness-codex-native-detail:fixAction",
    );
  });

  it("is owned by the Credential card's action that opens it", () => {
    hosts = [ONLINE];
    renderHarnesses("codex-native", "?tab=setup");

    fireEvent.click(screen.getByRole("button", { name: "Reconfigure" }));

    expect(screen.getByTestId("fix-dialog")).toHaveAttribute(
      "data-settings-overlay-owner",
      "harness-codex-native-credential:credentialAction",
    );
  });
});

describe("Harness page catalog rows", () => {
  it("names an inventory page's tab list, and keeps its row around the header", () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=connections");

    const detailRow = document.querySelector('[data-settings-item="harness-claude-native-detail"]');
    expect(detailRow).toContainElement(screen.getByRole("heading", { name: "Claude Code" }));
    const sectionTabs = screen.getByRole("tablist", { name: "Claude Code sections" });
    expect(detailRow).toContainElement(sectionTabs);
    expect(sectionTabs).toHaveAttribute(
      "data-settings-control",
      "harness-claude-native-detail:section",
    );
    const tabList = screen.getByRole("tablist", { name: "Claude Code view" });
    expect(detailRow).toContainElement(tabList);
    expect(tabList).toHaveAttribute("data-settings-control", "harness-claude-native-detail:tab");
  });

  it("names the setup warning's fix by its key, inside the harness row", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "codex-native": "binary-missing" } }];
    renderHarnesses("codex-native");

    const install = screen.getByRole("button", { name: "Install" });
    expect(install).toHaveAttribute(
      "data-settings-control",
      "harness-codex-native-detail:fixAction",
    );
    expect(
      document.querySelector('[data-settings-item="harness-codex-native-detail"]'),
    ).toContainElement(install);
    expect(
      document.querySelector('[data-settings-item="harness-codex-native-credential"]'),
    ).toBeTruthy();
  });

  it("names the credential card's action, Reconfigure, by its own control", () => {
    hosts = [ONLINE];
    renderHarnesses("codex-native", "?tab=setup");

    const reconfigure = screen.getByRole("button", { name: "Reconfigure" });
    expect(reconfigure).toHaveAttribute(
      "data-settings-control",
      "harness-codex-native-credential:credentialAction",
    );
    expect(
      document.querySelector('[data-settings-item="harness-codex-native-credential"]'),
    ).toContainElement(reconfigure);
  });
});

describe("Harness plugin and skill catalog rows", () => {
  it("lists a plugin row in its region and names the plugin page's tabs", () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=connections");

    selectTab("Plugins · 1");
    const pluginRow = screen.getByTestId("catalog-row-toolkit").closest("li");
    expect(pluginRow).toHaveAttribute("data-settings-region-row");
    expect(
      pluginRow?.closest('[data-settings-region="harness-claude-native-detail:plugins"]'),
    ).not.toBeNull();

    fireEvent.click(screen.getByTestId("catalog-row-toolkit"));
    expect(screen.getByRole("tablist", { name: "Plugin view" })).toHaveAttribute(
      "data-settings-control",
      "harness-claude-native-plugin:tab",
    );
    expect(
      document.querySelector('[data-settings-item="harness-claude-native-plugin"]'),
    ).toContainElement(screen.getByRole("heading", { name: "toolkit" }));
  });

  it("lists a skill row in its region and names the skill page's document", () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=connections");

    selectTab("Skills · 1");
    const skillRow = screen.getByTestId("catalog-row-review").closest("li");
    expect(skillRow).toHaveAttribute("data-settings-region-row");
    expect(
      skillRow?.closest('[data-settings-region="harness-claude-native-detail:skills"]'),
    ).not.toBeNull();

    fireEvent.click(screen.getByTestId("catalog-row-review"));
    expect(
      document.querySelector('[data-settings-item="harness-claude-native-skill"]'),
    ).toContainElement(screen.getByRole("heading", { name: "Instructions" }));
    expect(
      document.querySelector('[data-settings-content="harness-claude-native-skill:skill"]'),
    ).toContainElement(screen.getByRole("heading", { name: "Instructions" }));
  });
});

describe("Harness detail navigation", () => {
  const selected = (name: string) =>
    screen.getByRole("tab", { name }).getAttribute("aria-selected");

  it("defaults a configured agent detail to Defaults & limits and supports legacy ?tab=mcps (TS-03d)", () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "", "/settings/agents");
    expect(selected("Defaults & limits")).toBe("true");
    cleanup();
    renderHarnesses("claude-native", "?tab=mcps", "/settings/agents");
    expect(selected("Prompt & connections")).toBe("true");
    expect(selected("MCP servers · 2")).toBe("true");
  });

  it("opens host, Machine setup tab, and focuses Sign-in from a direct deep link (TS-03)", async () => {
    hosts = [
      ONLINE,
      {
        ...ONLINE,
        host_id: "h2",
        name: "host-b.local",
        configured_harnesses: { "codex-native": "needs-auth" },
      },
    ];
    renderHarnesses(
      "codex-native",
      "?host=h2&tab=setup#harness-codex-native-credential",
      "/settings/agents",
    );
    expect(screen.getByRole("radio", { name: "host-b.local" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(selected("Machine setup")).toBe("true");
    await waitFor(() => expect(screen.getByRole("button", { name: "Reconfigure" })).toHaveFocus());
  });

  it("re-reveals the same search result twice and follows Back/Forward history (TS-03b, TS-03c)", async () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "claude-native": "needs-auth" } }];
    renderHarnesses(
      "claude-native",
      "?tab=setup#harness-claude-native-credential",
      "/settings/agents",
    );
    expect(selected("Machine setup")).toBe("true");
    await waitFor(() => expect(screen.getByRole("button", { name: "Reconfigure" })).toHaveFocus());

    const mcpPath = settingsItemPath(MCP_SERVER_LIST_ENTRIES.entry("claude-native"));
    act(() => navigateTo(mcpPath));
    expect(selected("Prompt & connections")).toBe("true");
    await waitFor(() => expect(screen.getByRole("tab", { name: /^MCP servers/ })).toHaveFocus());

    selectTab("Defaults & limits");
    expect(selected("Defaults & limits")).toBe("true");

    act(() => navigateTo(mcpPath));
    expect(selected("Prompt & connections")).toBe("true");
    await waitFor(() => expect(screen.getByRole("tab", { name: /^MCP servers/ })).toHaveFocus());

    act(() => goHistory(-1));
    expect(selected("Defaults & limits")).toBe("true");

    act(() => goHistory(-1));
    expect(selected("Machine setup")).toBe("true");
    await waitFor(() => expect(screen.getByRole("button", { name: "Reconfigure" })).toHaveFocus());

    act(() => goHistory(2));
    expect(selected("Prompt & connections")).toBe("true");
    await waitFor(() => expect(screen.getByRole("tab", { name: /^MCP servers/ })).toHaveFocus());
  });

  it("closes an open plugin page when a credential or terminal search result navigates to Machine setup", async () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "claude-native": "needs-auth" } }];
    inventory = {
      ...INVENTORY,
      context: {
        ...INVENTORY.context,
        plugins: [
          { id: "plug-1", name: "super-plugin", harness: "claude", skills: [], mcp_servers: [] },
        ],
      },
    };
    renderHarnesses("claude-native", "?tab=plugins", "/settings/agents");
    fireEvent.click(screen.getByRole("button", { name: /super-plugin/ }));
    expect(screen.getByRole("button", { name: "Back to Plugins" })).toBeVisible();

    act(() => navigateTo("/settings/agents/claude-native#harness-claude-native-credential"));
    expect(screen.queryByRole("button", { name: "Back to Plugins" })).toBeNull();
    expect(selected("Machine setup")).toBe("true");
    await waitFor(() => expect(screen.getByRole("button", { name: "Reconfigure" })).toHaveFocus());
  });

  it("resets the inner catalog tab to MCP servers when Back returns to plain ?tab=connections", () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=connections", "/settings/agents");
    expect(selected("Prompt & connections")).toBe("true");
    expect(selected("MCP servers · 2")).toBe("true");

    act(() => navigateTo("/settings/agents/claude-native?tab=skills"));
    expect(selected("Skills · 1")).toBe("true");

    act(() => goHistory(-1));
    expect(selected("Prompt & connections")).toBe("true");
    expect(selected("MCP servers · 2")).toBe("true");
  });

  it("focuses the Machine setup tab with its canonical choice marker when the credential row is unavailable", async () => {
    hosts = [];
    renderHarnesses("codex-native", "#harness-codex-native-credential", "/settings/agents");
    const setupTab = screen.getByRole("tab", { name: "Machine setup" });
    expect(setupTab).toHaveAttribute("aria-selected", "true");
    expect(setupTab).toHaveAttribute("data-settings-choice", "Machine setup");
    await waitFor(() => expect(setupTab).toHaveFocus(), { timeout: 2_000 });
  });
});

describe("Harness details", () => {
  it("opens a host-reported harness before a matching catalog record exists", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "acp:example": true } }];
    renderHarnesses("acp%3Aexample", "", "/settings/agents");
    expect(screen.getByRole("heading", { name: "ACP · example" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Edit badge for ACP · example" })).toBeNull();
  });

  it("opens the SDK identity from its dependent row and saves its badge independently", async () => {
    const savedBadge = { label: "S", borderColor: "#025677", textColor: "#eeeeee" };
    writeAgentBadgePreferences({ version: 1, enabled: true, entries: { ag_sdk: savedBadge } });
    hosts = [{ ...ONLINE, configured_harnesses: { "codex-native": true, codex: true } }];
    const product = (harness: string, label: string): RegistryItem => ({
      key: `harness:${harness}`,
      harness,
      label,
      source: "builtin",
      section: "sdk",
      deployed: true,
      description: null,
    });
    registryData.items = [product("codex-native", "Codex"), product("codex", "Codex SDK")];
    registryData.legacyProducts = {
      ag_native: product("codex-native", "Codex"),
      ag_sdk: product("codex", "Codex SDK"),
    };
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <MemoryRouter initialEntries={["/settings/agents"]}>
            <Routes>
              <Route
                path="/settings/agents"
                element={
                  <AgentDefaultsTable
                    hosts={hosts}
                    master={{}}
                    field="model"
                    catalogs={[]}
                    harnesses={["codex-native", "codex"]}
                    agentIds={{ "codex-native": "ag_native", codex: "ag_sdk" }}
                    linkToDetails
                    onChange={vi.fn()}
                  />
                }
              />
              <Route path="/settings/agents/:harness" element={<SettingsHarnessesSection />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("link", { name: "Codex SDK details" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit badge for Codex SDK" }));
    expect(screen.getByTestId("agent-badge-preview")).toHaveStyle({ borderColor: "#025677" });
    fireEvent.click(screen.getByRole("button", { name: "Dark Pink outline" }));
    expect(screen.getByTestId("agent-badge-preview")).toHaveStyle({ borderColor: "#db2777" });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(readAgentBadgePreferences().entries.ag_sdk).toEqual(savedBadge);

    fireEvent.click(screen.getByRole("button", { name: "Edit badge for Codex SDK" }));
    expect(screen.getByTestId("agent-badge-preview")).toHaveStyle({ borderColor: "#025677" });
    fireEvent.click(screen.getByRole("button", { name: "Dark Pink outline" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(readAgentBadgePreferences().entries.ag_sdk).toEqual({
      ...savedBadge,
      borderColor: "#db2777",
    });
    expect(screen.getByTestId("agent-name-badge")).toHaveStyle({ borderColor: "#db2777" });
    expect(readAgentBadgePreferences().entries.ag_native).toBeUndefined();
  });

  it("shows the header, gateway credential, and catalog tabs for an installed harness", () => {
    hosts = [{ ...ONLINE, gateway_inference: { "claude-native": true } }];
    renderHarnesses("claude-native", "?tab=connections");

    expect(screen.getByRole("heading", { name: "Claude Code" })).toBeTruthy();
    // Counts and rows cover this harness's family only.
    expect(screen.getByRole("tab", { name: "MCP servers · 2" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Skills · 1" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Plugins · 1" })).toBeTruthy();
    // Known servers show their brand spelling, as on the tool-call rows.
    expect(within(screen.getByTestId("catalog-row-github")).getByText("GitHub")).toBeTruthy();
    expect(within(screen.getByTestId("catalog-row-linear")).getByText("Linear")).toBeTruthy();
    expect(screen.queryByTestId("catalog-row-docs")).toBeNull();

    // Sign-in and startup stay mounted on Machine setup.
    expect(screen.getByText("Isaac")).toBeTruthy();
    expect(screen.getByText("Databricks-managed credential via the Unity Gateway")).toBeTruthy();
    expect(screen.getByText("/opt/bin/claude")).toBeTruthy();
    for (const arg of STARTUP.args ?? []) expect(screen.getAllByText(arg)).toHaveLength(1);
    expect(screen.getByText(/Sessions and workspaces may override/)).toBeTruthy();
    expect(screen.getByText(/harness.claude-native in ~\/.omnigent\/config.yaml/)).toBeTruthy();
  });

  it("keeps the gateway label when databricks_features is false", () => {
    databricksFeatures = false;
    hosts = [{ ...ONLINE, gateway_inference: { "claude-native": true } }];
    renderHarnesses("claude-native");
    expect(screen.getByText("Isaac")).toBeInTheDocument();
    expect(
      screen.getByText("Databricks-managed credential via the Unity Gateway"),
    ).toBeInTheDocument();
  });

  it("keeps tool discovery lazy and shows host-reported details", () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=connections");

    // Collapsed rows have no tool count or status until probed.
    const linear = screen.getByTestId("catalog-row-linear");
    expect(within(linear).getByText("toolkit plugin")).toBeTruthy();
    expect(linear.tagName).toBe("BUTTON");
    expect(mcpLookups.every((lookup) => !lookup[4])).toBe(true);
    expect(screen.queryByText(/\d+ tools?/)).toBeNull();

    selectTab("Skills · 1");
    const review = screen.getByTestId("catalog-row-review");
    expect(within(review).getByText("Review diffs.")).toBeTruthy();
    expect(review.tagName).toBe("BUTTON");
    expect(contentLookup).toBeNull();
  });

  it("shows a plugin's skills and bundled MCP servers", () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=connections");

    selectTab("Plugins · 1");
    fireEvent.click(screen.getByTestId("catalog-row-toolkit"));

    expect(screen.getByRole("heading", { name: "toolkit" })).toBeTruthy();
    expect(screen.getByText("2 skills · 1 MCP")).toBeTruthy();
    expect(screen.getByText("lint")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Back to Plugins" }));
    expect(screen.getByRole("tab", { name: "Plugins · 1" }).getAttribute("aria-selected")).toBe(
      "true",
    );
  });

  it.each([false, true])("shows the MCP listing error (unsupported: %s)", (mcpUnsupported) => {
    hosts = [ONLINE];
    inventory = { ...INVENTORY, status: "loading" };
    renderHarnesses("claude-native", "?tab=connections");
    expect(screen.getByText("Loading MCP servers…")).toBeTruthy();
    expect(screen.getByRole("tab", { name: "MCP servers" })).toBeTruthy();
    cleanup();

    inventory = { ...INVENTORY, unavailable: ["mcps"], mcpUnsupported };
    renderHarnesses("claude-native", "?tab=connections");
    expect(
      screen.getByText(
        mcpUnsupported
          ? "Please update host my-laptop to list MCP servers."
          : "Couldn't load MCP servers from my-laptop.",
      ),
    ).toBeTruthy();
  });

  it("says the catalog isn't listed for a ready harness the inventory doesn't cover", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "opencode-native": true } }];
    renderHarnesses("opencode-native", "?tab=connections");

    expect(screen.getByText(/aren't listed for OpenCode yet/)).toBeTruthy();
    expect(screen.queryByRole("tab", { name: /MCP servers/ })).toBeNull();
  });

  it("lists Pi's MCP servers without offering a tool probe", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "pi-native": true } }];
    inventory = {
      ...INVENTORY,
      context: {
        ...INVENTORY.context,
        mcps: [
          ...INVENTORY.context.mcps,
          { id: "pi:wiki", name: "wiki", harness: "pi", detail: "wiki.example.com" },
        ],
      },
    };
    renderHarnesses("pi-native", "?tab=connections");

    expect(inventoryFamilies).toEqual(["pi"]);
    expect(screen.getByRole("tab", { name: "MCP servers · 1" })).toBeTruthy();
    const wiki = screen.getByTestId("catalog-row-wiki");
    expect(within(wiki).getByText("wiki.example.com")).toBeTruthy();
    expect(wiki.tagName).not.toBe("BUTTON");
    expect(screen.queryByTestId("catalog-row-github")).toBeNull();
    expect(mcpLookups).toEqual([]);
  });

  it("lists Pi's skills without opening their contents", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "pi-native": true } }];
    inventory = {
      ...INVENTORY,
      context: {
        ...INVENTORY.context,
        skills: [...INVENTORY.context.skills, { id: "pi:plan", name: "plan", harness: "pi" }],
      },
    };
    renderHarnesses("pi-native", "?tab=connections");

    selectTab("Skills · 1");
    expect(screen.getByTestId("catalog-row-plan").tagName).not.toBe("BUTTON");
    expect(contentLookup).toBeNull();
  });

  it("uses the credential card as the warning for a missing credential", () => {
    hosts = [ONLINE];
    renderHarnesses("codex-native", "?tab=setup");

    expect(screen.queryByText(/Codex can’t sign in on my-laptop/)).toBeNull();
    expect(
      screen.getByText(
        "No ChatGPT account or API key on my-laptop, so new sessions can’t use Codex.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("Not signed in")).toBeTruthy();
    expect(screen.getAllByRole("button", { name: "Reconfigure" })).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Reconfigure credential" })).toBeNull();
    selectTab("Prompt & connections");
    expect(screen.getByRole("tab", { name: /MCP servers/ })).toBeTruthy();
  });

  it("opens reconfiguration from the credential card", () => {
    hosts = [ONLINE];
    renderHarnesses("codex-native", "?tab=setup");

    fireEvent.click(screen.getByRole("button", { name: "Reconfigure" }));
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "reconfigure");

    cleanup();
    renderHarnesses("codex-native", "?tab=setup");
    fireEvent.click(
      screen
        .getByText(/No ChatGPT account or API key on my-laptop/)
        .closest("button") as HTMLButtonElement,
    );
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "reconfigure");
  });

  it("shows account identity and provider labels from host metadata", () => {
    hosts = [
      {
        ...ONLINE,
        configured_harnesses: {
          "claude-native": true,
          "codex-native": true,
          "pi-native": true,
          "opencode-native": true,
        },
        harness_accounts: {
          claude: {
            kind: "subscription",
            email: "person@example.com",
            plan: "Max",
          },
          codex: { kind: "chatgpt", email: "codex@example.com", plan: "Plus" },
          pi: {
            kind: "providers",
            providers: [{ id: "anthropic", label: "Anthropic", auth_type: "oauth" }],
          },
          opencode: {
            kind: "providers",
            providers: [
              { id: "anthropic", label: "Anthropic", auth_type: "api_key" },
              { id: "openrouter", label: "OpenRouter", auth_type: "api_key" },
            ],
          },
        },
      },
    ];
    renderHarnesses("opencode-native");
    expect(screen.getByText("Providers")).toBeTruthy();
    expect(screen.getByText("Anthropic (API key) · OpenRouter (API key)")).toBeTruthy();
  });

  it("shows an expired amber credential card without a duplicate banner", () => {
    hosts = [
      {
        ...ONLINE,
        harness_accounts: {
          codex: {
            kind: "chatgpt",
            email: "codex@example.com",
            plan: "Plus",
            expired: true,
          },
        },
      },
    ];
    renderHarnesses("codex-native", "?tab=setup");

    expect(screen.getByText("Sign-in expired")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Sign in again" })).toBeTruthy();
    expect(screen.queryByText(/Codex can’t sign in/)).toBeNull();
  });

  it("keeps a ready gateway credential authoritative over stale account metadata", () => {
    hosts = [
      {
        ...ONLINE,
        configured_harnesses: { "codex-native": true },
        gateway_inference: { "codex-native": true },
        harness_accounts: { codex: { kind: "unknown", expired: true } },
      },
    ];
    renderHarnesses("codex-native");

    expect(screen.getAllByText("Isaac").length).toBeGreaterThan(0);
    expect(screen.queryByText("Not signed in")).toBeNull();
    expect(screen.queryByText("Sign-in expired")).toBeNull();
  });

  it("keeps ready provider metadata authoritative over an expired probe", () => {
    hosts = [
      {
        ...ONLINE,
        configured_harnesses: { "opencode-native": true },
        harness_accounts: {
          opencode: {
            kind: "providers",
            expired: true,
            providers: [{ id: "anthropic", label: "Anthropic", auth_type: "api_key" }],
          },
        },
      },
    ];
    renderHarnesses("opencode-native");

    expect(screen.getByText("Providers")).toBeTruthy();
    expect(screen.queryByText("Not signed in")).toBeNull();
    expect(screen.queryByText("Sign-in expired")).toBeNull();
  });

  it("opens switch-account confirmation for a ready subscription", () => {
    hosts = [
      {
        ...ONLINE,
        harness_login_supported: true,
        harness_accounts: {
          claude: {
            kind: "subscription",
            email: "person@example.com",
            plan: "Pro",
          },
        },
      },
    ];
    renderHarnesses("claude-native", "?tab=setup");

    fireEvent.click(screen.getByRole("button", { name: "Switch account" }));
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "switch");
  });

  it("does not offer account switching when the host lacks login support", () => {
    hosts = [
      {
        ...ONLINE,
        harness_accounts: {
          claude: { kind: "subscription", email: "person@example.com", plan: "Pro" },
        },
      },
    ];
    renderHarnesses("claude-native");

    expect(screen.queryByRole("button", { name: "Switch account" })).toBeNull();
    expect(screen.getAllByText("Configured").length).toBeGreaterThan(0);
  });

  it.each([
    ["codex-native", { kind: "api_key" as const }],
    [
      "opencode-native",
      {
        kind: "providers" as const,
        providers: [{ id: "anthropic", label: "Anthropic", auth_type: "api_key" as const }],
      },
    ],
  ])("does not offer account switching for %s non-subscription credentials", (harness, account) => {
    hosts = [
      {
        ...ONLINE,
        configured_harnesses: { [harness]: true },
        harness_login_supported: true,
        harness_accounts: { [harness === "codex-native" ? "codex" : "opencode"]: account },
      },
    ];
    renderHarnesses(harness);
    if (screen.queryByRole("tab", { name: "Machine setup" })) selectTab("Machine setup");

    expect(screen.queryByRole("button", { name: "Switch account" })).toBeNull();
  });

  it("uses Update for an outdated harness", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "codex-native": "version-too-low" } }];
    renderHarnesses("codex-native");

    expect(
      screen.getByText(
        "Codex is out of date on my-laptop. Update it so new sessions can use Codex.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText("Not signed in")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "update");
  });

  it("uses Set up tmux when the host has no usable tmux", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "codex-native": "tmux-unavailable" } }];
    renderHarnesses("codex-native");

    expect(
      screen.getByText(
        "Codex needs tmux 3.3 or newer on my-laptop. Install or upgrade tmux so new sessions can use Codex.",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Install" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Set up tmux" }));
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "tmux");
  });

  it("uses Set up for a not-installed Cursor harness", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "cursor-native": "binary-missing" } }];
    renderHarnesses("cursor-native");

    expect(screen.queryByRole("button", { name: "Install" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Set up" }));
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "install");
  });

  it("uses Set up instead of Update for an outdated Cursor harness", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "cursor-native": "version-too-low" } }];
    renderHarnesses("cursor-native");

    expect(screen.queryByRole("button", { name: "Update" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Set up" }));
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "update");
  });

  it("uses the credential-card Reconfigure action for Cursor needs-auth", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "cursor-native": "needs-auth" } }];
    renderHarnesses("cursor-native", "?tab=setup");

    expect(screen.queryByRole("button", { name: "Set up" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Reconfigure" }));
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "reconfigure");
  });

  it("uses generic credential copy for Pi needs-auth", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "pi-native": "needs-auth" } }];
    renderHarnesses("pi-native");

    expect(
      screen.getByText(
        "No API key or gateway credential on my-laptop, so new sessions can’t use Pi.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/No Claude subscription or API key/)).toBeNull();
  });

  it("uses Claude credential copy for Claude needs-auth", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "claude-native": "needs-auth" } }];
    renderHarnesses("claude-native");

    expect(
      screen.getByText(
        "No Claude subscription or API key on my-laptop, so new sessions can’t use Claude Code.",
      ),
    ).toBeTruthy();
  });

  it("never calls a missing binary reconfiguration", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "codex-native": "binary-missing" } }];
    renderHarnesses("codex-native");

    expect(screen.getAllByText("Not installed")).toHaveLength(2);
    expect(screen.queryByText("Needs reconfiguration")).toBeNull();
  });

  it("keeps an unconfigured credential family on the install path", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "codex-native": false } }];
    renderHarnesses("codex-native");

    expect(screen.getAllByText("Not configured")).toHaveLength(2);
    expect(screen.getByText(/Codex isn’t set up on my-laptop/)).toBeTruthy();
    expect(screen.queryByText("Not signed in")).toBeNull();
    expect(screen.queryByText(/No ChatGPT account or API key on my-laptop/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Install" }));
    expect(screen.getByTestId("fix-dialog")).toHaveAttribute("data-mode", "install");
  });

  it("uses dedicated recovery copy for a readiness error", () => {
    hosts = [{ ...ONLINE, configured_harnesses: { "codex-native": "readiness-error" } }];
    renderHarnesses("codex-native");

    expect(
      screen.getByText("Codex isn’t working on my-laptop. Run setup again to fix it."),
    ).toBeTruthy();
    expect(screen.queryByText(/credential is missing/)).toBeNull();
  });

  it("applies the fixed readiness immediately and shows the ready notice", () => {
    hosts = [ONLINE];
    const queryClient = renderHarnesses("codex-native", "?tab=setup");
    const hostsKey = ["hosts", { includeSandbox: false }];
    queryClient.setQueryData(hostsKey, [ONLINE]);

    fireEvent.click(screen.getByRole("button", { name: "Reconfigure" }));
    fireEvent.click(screen.getByRole("button", { name: "Complete fix" }));

    expect(screen.getByText("Codex is ready on my-laptop. Checked just now.")).toBeTruthy();
    expect(screen.getByText("· Isaac")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Reconfigure" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reconfigure credential" })).toBeNull();
    expect(queryClient.getQueryData<Host[]>(hostsKey)?.[0].configured_harnesses).toEqual({
      "codex-native": true,
    });
    expect(queryClient.getQueryData<Host[]>(hostsKey)?.[0].gateway_inference).toEqual({
      "codex-native": true,
    });
  });

  it("keeps the original broken detail when harness_install is disabled", () => {
    harnessInstall = false;
    hosts = [ONLINE];
    renderHarnesses("codex-native");

    expect(screen.getByText(/Set up Codex on my-laptop/)).toBeTruthy();
    expect(screen.queryByText("Machine")).toBeNull();
    expect(screen.queryByRole("tab", { name: /MCP servers/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reconfigure" })).toBeNull();
    expect(screen.queryByText("Not signed in")).toBeNull();
    expect(screen.queryByText(/No ChatGPT account or API key on my-laptop/)).toBeNull();
  });

  it("keeps the working detail unchanged when harness_install is disabled", () => {
    harnessInstall = false;
    hosts = [{ ...ONLINE, gateway_inference: { "claude-native": true } }];
    renderHarnesses("claude-native");

    expect(screen.getByText("Unity Gateway")).toBeTruthy();
    expect(screen.queryByText("Isaac")).toBeNull();
    expect(screen.queryByText("Machine")).toBeNull();
  });

  it("hides fix actions for a managed sandbox host", () => {
    hosts = [{ ...ONLINE, sandbox_provider: "modal" }];
    renderHarnesses("codex-native");

    expect(screen.queryByRole("button", { name: "Reconfigure" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reconfigure credential" })).toBeNull();
    expect(screen.queryByTestId("fix-dialog")).toBeNull();
  });

  it("hides Sign in again for an expired account on a managed sandbox host", () => {
    hosts = [
      {
        ...ONLINE,
        sandbox_provider: "modal",
        harness_accounts: { codex: { kind: "chatgpt", expired: true } },
      },
    ];
    renderHarnesses("codex-native");

    expect(screen.getByLabelText("Needs reconfiguration: Missing credentials")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Sign in again" })).toBeNull();
  });

  it("reports an unknown agent slug", () => {
    hosts = [ONLINE];
    renderHarnesses("not-a-harness");

    expect(screen.getByText("Agent not found.")).toBeInTheDocument();
  });
});

describe("Launch settings compatibility", () => {
  it.each(["claude-native", "codex-native"])(
    "shows one startup configuration with separate env values and arguments for %s",
    (harness) => {
      hosts = [{ ...ONLINE, configured_harnesses: { [harness]: true } }];
      startupData = {
        ...STARTUP,
        command: "isaac",
        resolved_path: "/opt/bin/isaac",
        args: ["codex", "--", ""],
        configured_command: "/usr/bin/env",
        configured_args: [
          "-i",
          "-u",
          "REMOVED",
          "TOKEN=synthetic-secret=with spaces",
          "EMPTY=",
          "isaac",
          "codex",
          "--",
          "",
        ],
        environment: {
          inherit: false,
          variables: { TOKEN: "synthetic-secret=with spaces", EMPTY: "" },
          unset: ["REMOVED"],
        },
      };
      renderHarnesses(harness, "?tab=setup");
      const startupSection = screen
        .getByRole("heading", { name: "Startup configuration" })
        .closest("section")!;
      expect(
        within(startupSection)
          .getAllByRole("heading", { level: 3 })
          .map((heading) => heading.textContent),
      ).toEqual(["Command", "Environment", "Arguments"]);
      expect(within(startupSection).getByText("/opt/bin/isaac")).toBeTruthy();
      const envSection = within(startupSection)
        .getByRole("heading", { name: "Environment" })
        .closest("div")!;
      expect(within(envSection).getByText("TOKEN")).toBeTruthy();
      expect(within(envSection).getByText("synthetic-secret=with spaces")).toBeTruthy();
      expect(within(envSection).getByText("EMPTY")).toBeTruthy();
      expect(within(envSection).getByText('""')).toBeTruthy();
      expect(within(envSection).getByText("Inherited environment cleared.")).toBeTruthy();
      expect(within(envSection).getByText("REMOVED")).toBeTruthy();
      const argsSection = within(startupSection)
        .getByRole("heading", { name: "Arguments" })
        .closest("div")!;
      expect(
        within(argsSection)
          .getAllByRole("listitem")
          .map((item) => item.textContent),
      ).toEqual(["codex", "--", '""']);
      expect(screen.queryByText("Configured invocation")).toBeNull();
      expect(screen.queryByText("Environment overrides")).toBeNull();
      expect(screen.queryByText("Startup arguments")).toBeNull();
      expect(screen.queryByText("/usr/bin/env")).toBeNull();
      expect(screen.queryByText("TOKEN=synthetic-secret=with spaces")).toBeNull();
      expect(screen.getAllByText("synthetic-secret=with spaces")).toHaveLength(1);
      expect(screen.getByText(/not a running session's full command or environment/)).toBeTruthy();
    },
  );

  it("does not invent env settings for an opaque env wrapper", () => {
    hosts = [ONLINE];
    startupData = {
      ...STARTUP,
      command: "/usr/bin/env",
      resolved_path: "/usr/bin/env",
      args: ["-S", "TOKEN=synthetic-secret isaac codex --"],
      configured_command: "/usr/bin/env",
      configured_args: ["-S", "TOKEN=synthetic-secret isaac codex --"],
      environment: null,
    };
    renderHarnesses("claude-native", "?tab=setup");
    expect(screen.getByText(/Cannot separate environment values/)).toBeTruthy();
    expect(screen.getByText("/usr/bin/env")).toBeTruthy();
    expect(screen.getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "-S",
      "TOKEN=synthetic-secret isaac codex --",
    ]);
    expect(screen.queryByText("Inherited values are not listed.")).toBeNull();
    expect(screen.queryByText("Configured invocation")).toBeNull();
  });

  it("requests an update when the host reports args without env metadata", () => {
    hosts = [ONLINE];
    startupData = { ...STARTUP, configured_args: undefined, environment: undefined };
    renderHarnesses("claude-native");
    expect(screen.getByText("Update my-laptop to see environment settings.")).toBeTruthy();
    expect(screen.queryByText("Configured invocation")).toBeNull();
  });

  it("asks for a host update when an older host reports only the argument count", () => {
    hosts = [ONLINE];
    startupData = { ...STARTUP, args: null, configured_args: null, environment: null };
    renderHarnesses("claude-native");
    expect(
      screen.getByText("4 configured arguments. Update my-laptop to view values."),
    ).toBeTruthy();
  });

  it.each([404, 501, 502])("keeps the credential when startup returns %s", (status) => {
    hosts = [ONLINE];
    startupError = new ApiError("unavailable", status, null);
    renderHarnesses("claude-native");
    expect(screen.getByText("Signed in")).toBeTruthy();
    expect(screen.queryByText("Startup configuration")).toBeNull();
    if (status === 501)
      expect(screen.getByText("Update my-laptop to see launch settings.")).toBeTruthy();
    if (status === 502)
      expect(screen.getByText("Couldn't load launch settings from my-laptop.")).toBeTruthy();
    if (status === 404) expect(screen.queryByText(/launch settings/)).toBeNull();
  });

  it("switches the detail host through the host segment", () => {
    hosts = [ONLINE, { ...ONLINE, host_id: "h2", name: "second-host" }];
    renderHarnesses("claude-native");
    fireEvent.click(screen.getByRole("radio", { name: "second-host" }));
    expect(startupCalls).toHaveBeenLastCalledWith("h2", "claude-native");
  });
});

it("shows installed plugin metadata and disabled bundled servers", () => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      plugins: [
        {
          id: "claude:hooks@market",
          harness: "claude",
          name: "hooks",
          skills: [],
          description: "Hook helpers",
          marketplace: "market",
          version: "1.2.3",
          enabled: false,
          mcp_servers: ["bundled"],
          has_hooks: true,
          has_commands: true,
        },
      ],
    },
  };
  renderHarnesses("claude-native", "?tab=connections");
  selectTab("Plugins · 1");
  expect(screen.getByTestId("catalog-row-hooks").textContent).toContain("Disabled");
  fireEvent.click(screen.getByTestId("catalog-row-hooks"));
  expect(screen.getByText("Hook helpers")).toBeTruthy();
  expect(screen.getByText(/v1\.2\.3 · market · Disabled/)).toBeTruthy();
  selectTab("MCPs · 1");
  expect(screen.getByTestId("catalog-row-bundled")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Back to Plugins" }));
  expect(screen.getByRole("tab", { name: "Plugins · 1" }).getAttribute("aria-selected")).toBe(
    "true",
  );
});

it.each(["codex-native", "cursor-native"])(
  "does not request Claude plugin metadata on %s",
  (harness) => {
    hosts = [{ ...ONLINE, configured_harnesses: { [harness]: true } }];
    renderHarnesses(harness);
    expect(pluginMetadataRequested).toBe(false);
  },
);

it("opens skill markdown only on demand and returns to Skills", () => {
  hosts = [ONLINE];
  renderHarnesses("claude-native", "?tab=connections");
  expect(contentLookup).toBeNull();
  selectTab("Skills · 1");
  fireEvent.click(screen.getByTestId("catalog-row-review"));
  expect(contentLookup).toEqual([ONLINE.host_id, "claude-native", "review"]);
  expect(screen.getByRole("heading", { name: "Instructions" })).toBeTruthy();
  expect(document.querySelector("img")).toBeNull();
  expect(document.querySelector("script")).toBeNull();
  expect(screen.queryByRole("link", { name: "guide" })).toBeNull();
  expect(screen.getByRole("link", { name: "docs" }).getAttribute("href")).toBe(
    "https://example.test/docs",
  );
  fireEvent.click(screen.getByRole("button", { name: "Back to Skills" }));
  expect(screen.getByRole("tab", { name: "Skills · 1" }).getAttribute("aria-selected")).toBe(
    "true",
  );
});

it("opens a namespaced plugin skill and returns to that plugin", () => {
  hosts = [ONLINE];
  contentQuery = { data: { ...CONTENT, truncated: true }, isPending: false };
  renderHarnesses("claude-native", "?tab=connections");
  selectTab("Plugins · 1");
  fireEvent.click(screen.getByTestId("catalog-row-toolkit"));
  fireEvent.click(screen.getByTestId("catalog-row-lint"));
  expect(contentLookup).toEqual([ONLINE.host_id, "claude-native", "toolkit:lint"]);
  expect(screen.getByText(/Contents truncated/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Back to toolkit" }));
  expect(screen.getByRole("heading", { name: "toolkit" })).toBeTruthy();
});

it.each([501, 502, 504])("reports skill content failures (%s)", (status) => {
  hosts = [ONLINE];
  contentQuery = { error: new ApiError("private", status, null), isPending: false };
  renderHarnesses("claude-native", "?tab=connections");
  selectTab("Skills · 1");
  fireEvent.click(screen.getByTestId("catalog-row-review"));
  expect(
    screen.getByText(
      status === 501 ? "Update my-laptop to see skill contents." : "Couldn't load skill contents.",
    ),
  ).toBeTruthy();
  expect(screen.queryByText("private")).toBeNull();
});

it("disables plain and plugin skill links after an old-server 404", () => {
  hosts = [ONLINE];
  contentQuery = { error: new ApiError("404", 404, null), isPending: false };
  renderHarnesses("claude-native", "?tab=connections");
  selectTab("Skills · 1");
  fireEvent.click(screen.getByTestId("catalog-row-review"));
  expect(screen.getByTestId("catalog-row-review").tagName).not.toBe("BUTTON");
  expect(screen.queryByText("Couldn't load skill contents.")).toBeNull();
  selectTab("Plugins · 1");
  fireEvent.click(screen.getByTestId("catalog-row-toolkit"));
  expect(screen.getByTestId("catalog-row-lint").tagName).not.toBe("BUTTON");
});

it.each([false, true])("opens installed plugin skill IDs when enabled=%s", (enabled) => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      plugins: ["first", "second"].map((marketplace) => ({
        id: marketplace,
        name: "toolkit",
        harness: "claude",
        marketplace,
        enabled,
        skills: ["lint"],
        skill_entries: [{ id: `${marketplace}-skill`, name: "lint" }],
      })),
    },
  };
  renderHarnesses("claude-native", "?tab=connections");
  selectTab("Plugins · 2");
  fireEvent.click(screen.getAllByTestId("catalog-row-toolkit")[1]);
  fireEvent.click(screen.getByTestId("catalog-row-lint"));
  expect(contentSource).toBe("second-skill");
  expect(contentLookup).toEqual([ONLINE.host_id, "claude-native", "toolkit:lint"]);
  expect(screen.getByRole("heading", { name: "Instructions" })).toBeTruthy();
});

it("requests a host update instead of guessing installed skill identity", () => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      plugins: [
        {
          ...INVENTORY.context.plugins[0],
          marketplace: "market",
          enabled: true,
        },
      ],
    },
  };
  renderHarnesses("claude-native", "?tab=connections");
  selectTab("Plugins · 1");
  fireEvent.click(screen.getByTestId("catalog-row-toolkit"));
  expect(screen.getByText("Update my-laptop to read installed plugin skills.")).toBeTruthy();
  expect(screen.getByTestId("catalog-row-lint").tagName).not.toBe("BUTTON");
  expect(contentLookup).toBeNull();
});

it("probes only the expanded server, showing its tools, count and status", () => {
  hosts = [ONLINE];
  renderHarnesses("claude-native", "?tab=connections");
  expect(mcpLookups.every((lookup) => !lookup[4])).toBe(true);
  expect(screen.queryByRole("status")).toBeNull();
  fireEvent.click(screen.getByTestId("catalog-row-linear"));
  expect(mcpLookups).toContainEqual([ONLINE.host_id, "claude", "linear", "toolkit", true]);
  expect(mcpLookups.some((lookup) => lookup[2] === "github" && lookup[4])).toBe(false);
  expect(screen.getByText("read_docs")).toBeTruthy();
  const toolDetails = screen.getByText("Read documentation").closest("details")!;
  expect(toolDetails.open).toBe(false);
  fireEvent.click(screen.getByText("read_docs"));
  expect(toolDetails.open).toBe(true);
  expect(screen.getByText("· 1 tool")).toBeTruthy();
  expect(screen.getByRole("status").textContent).toBe("Connected");
  expect(screen.getByRole("status").firstElementChild).toHaveClass("bg-success");
  expect(screen.queryByText(/Tools reported when probed/)).toBeNull();
  fireEvent.click(screen.getByTestId("catalog-row-linear"));
  expect(screen.queryByText("read_docs")).toBeNull();
});

it("uses the same lazy tools accordion on plugin pages", () => {
  hosts = [ONLINE];
  renderHarnesses("claude-native", "?tab=connections");
  selectTab("Plugins · 1");
  fireEvent.click(screen.getByTestId("catalog-row-toolkit"));
  selectTab("MCPs · 1");
  expect(mcpLookups.every((lookup) => !lookup[4])).toBe(true);
  fireEvent.click(screen.getByTestId("catalog-row-linear"));
  expect(screen.getByText("read_docs")).toBeTruthy();
  expect(mcpLookups).toContainEqual([ONLINE.host_id, "claude", "linear", "toolkit", true]);
});

it.each([
  [501, "Update my-laptop to list tools."],
  [502, "Couldn't reach GitHub."],
  [503, "Host is busy probing other MCP servers. Collapse and reopen to retry."],
  [504, "Couldn't reach GitHub."],
])("shows the MCP error for %s", (status, message) => {
  hosts = [ONLINE];
  mcpResult = { error: new ApiError("private", status, null), isPending: false };
  renderHarnesses("claude-native");
  fireEvent.click(screen.getByTestId("catalog-row-github"));
  expect(screen.getByText(message)).toBeTruthy();
  expect(screen.queryByText("private")).toBeNull();
});

it("hides MCP expansion on old-server 404", () => {
  hosts = [ONLINE];
  mcpResult = { error: new ApiError("404", 404, null), isPending: false };
  renderHarnesses("claude-native");
  fireEvent.click(screen.getByTestId("catalog-row-github"));
  expect(screen.getByTestId("catalog-row-github").tagName).not.toBe("BUTTON");
  expect(screen.getByTestId("catalog-row-linear").tagName).not.toBe("BUTTON");
  // The fallback rows use the same display names as the expandable ones.
  expect(within(screen.getByTestId("catalog-row-github")).getByText("GitHub")).toBeTruthy();
  expect(within(screen.getByTestId("catalog-row-linear")).getByText("Linear")).toBeTruthy();
  expect(screen.queryByText("Couldn't reach GitHub.")).toBeNull();
});

it.each([
  [
    "needs_auth",
    "Needs auth",
    "bg-warning",
    "Authentication required. Harness sign-in credentials cannot be reused for this probe.",
  ],
  ["timeout", "Failed to connect", "bg-destructive", "MCP probe timed out."],
  ["unreachable", "Failed to connect", "bg-destructive", "Couldn't reach this MCP server."],
  [
    "unsupported",
    "Failed to connect",
    "bg-destructive",
    "This MCP configuration cannot be probed from the host.",
  ],
])("reports probe status %s without a tool count", (connection, statusLabel, color, detail) => {
  hosts = [ONLINE];
  mcpResult = { data: { tools: [], connection, truncated: false }, isPending: false };
  renderHarnesses("claude-native", "?tab=connections");
  fireEvent.click(screen.getByTestId("catalog-row-github"));
  const status = screen.getByRole("status");
  expect(status.textContent).toBe(statusLabel);
  expect(status.firstElementChild).toHaveClass(color);
  expect(screen.getByText(detail)).toBeTruthy();
  expect(screen.queryByText(/· 0 tools/)).toBeNull();
});

it.each([false, true])("uses installed MCP identity and honors enabled=%s", async (enabled) => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      mcps: ["first", "second"].map((marketplace) => ({
        id: `inventory-${marketplace}`,
        name: "docs",
        harness: "claude",
        plugin: "toolkit",
        detail: "toolkit plugin · host",
        sourceId: `${marketplace}-mcp`,
        enabled: true,
        locked: false,
      })),
      plugins: ["first", "second"].map((marketplace) => ({
        id: marketplace,
        name: "toolkit",
        harness: "claude",
        marketplace,
        enabled,
        skills: [],
        mcp_servers: ["docs"],
        mcp_entries: [{ id: `${marketplace}-mcp`, name: "docs" }],
      })),
    },
  };
  const client = renderHarnesses("claude-native", "?tab=connections");
  selectTab("Plugins · 2");
  fireEvent.click(screen.getAllByTestId("catalog-row-toolkit")[1]);
  selectTab("MCPs · 1");
  const toggle = screen.getByRole("switch", { name: "Enable MCP server: docs for claude" });
  expect(toggle).toHaveAttribute("aria-checked", "true");
  expect(screen.queryByText("toolkit plugin · host")).toBeNull();
  const row = screen.getByTestId("catalog-row-docs");
  fireEvent.click(row);
  if (enabled) {
    expect(mcpSources).toContain("second-mcp");
    expect(mcpSources).not.toContain("first-mcp");
    expect(screen.getByText("read_docs")).toBeTruthy();
  } else {
    expect(row.tagName).not.toBe("BUTTON");
    expect(screen.getByText(/This plugin is disabled/)).toBeTruthy();
    expect(mcpSources).toEqual([]);
    expect(mcpLookups.every((lookup) => !lookup[4])).toBe(true);
  }
  const refreshEnablement = async (serverEnabled: boolean) => {
    inventory = {
      ...inventory,
      context: {
        ...inventory.context,
        mcps: inventory.context.mcps.map((server) =>
          server.sourceId === "second-mcp" ? { ...server, enabled: serverEnabled } : server,
        ),
      },
    };
    mcpLookups = [];
    hosts = [{ ...ONLINE, name: `host-${serverEnabled}` }];
    await act(async () => {
      client.setQueryData(["hosts", { includeSandbox: false }], hosts);
    });
    expect(screen.getByRole("heading", { name: "toolkit" })).toBeInTheDocument();
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", String(serverEnabled)));
    expect(mcpLookups.every((lookup) => !lookup[4])).toBe(true);
  };
  await refreshEnablement(false);
  await refreshEnablement(true);
});

it("requests a host update instead of guessing installed MCP identity", () => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      mcps: [{ id: "docs", name: "docs", harness: "claude", plugin: "toolkit", enabled: false }],
      plugins: [
        {
          ...INVENTORY.context.plugins[0],
          marketplace: "market",
          enabled: true,
          mcp_servers: ["docs"],
        },
      ],
    },
  };
  renderHarnesses("claude-native", "?tab=connections");
  selectTab("Plugins · 1");
  fireEvent.click(screen.getByTestId("catalog-row-toolkit"));
  selectTab("MCPs · 1");
  expect(screen.getByText("Update my-laptop to inspect installed plugin MCP tools.")).toBeTruthy();
  expect(screen.getByTestId("catalog-row-docs").tagName).not.toBe("BUTTON");
  expect(mcpSources).toEqual([]);
  expect(
    screen.getByRole("switch", { name: "Enable MCP server: docs for claude" }),
  ).toHaveAttribute("aria-checked", "false");
});

it("keeps old-host and unsupported harness rows without a switch", () => {
  hosts = [ONLINE];
  renderHarnesses("claude-native");
  expect(screen.queryByRole("switch", { name: /^Enable MCP server:/ })).toBeNull();
});

it.each([false, true])("renders MCP enabled=%s and suppresses off probes", (enabled) => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      mcps: [{ id: "docs", name: "docs", harness: "claude", enabled }],
    },
  };
  renderHarnesses("claude-native", "?tab=connections");
  expect(
    screen.getByRole("switch", { name: "Enable MCP server: docs for claude" }),
  ).toHaveAttribute("aria-checked", String(enabled));
  fireEvent.click(screen.getByTestId("catalog-row-docs"));
  if (!enabled) {
    expect(screen.getByText("Off")).toBeInTheDocument();
    expect(mcpLookups.every((lookup) => !lookup[4])).toBe(true);
    expect(screen.getByTestId("catalog-row-docs")).toHaveClass("opacity-50");
  } else expect(mcpLookups).toContainEqual(["h1", "claude", "docs", undefined, true]);
});

it.each(["claude-native", "codex-native"] as const)(
  "reveals %s's MCP servers tab for a search result in its MCP list",
  async (harness) => {
    hosts = [ONLINE];
    const page = `/settings/agents/${harness}`;
    const path = settingsItemPath(MCP_SERVER_LIST_ENTRIES.entry(harness), "enabled");
    expect(path.startsWith(`${page}#`)).toBe(true);
    renderHarnesses(harness, path.slice(page.length));
    const tab = screen.getByRole("tab", { name: /^MCP servers/ });
    await waitFor(() => expect(tab).toHaveFocus());
    expect(tab.closest("[data-settings-item]")).toHaveAttribute(SETTINGS_HIGHLIGHT_ATTRIBUTE);
  },
);

describe("a search result picked while its harness page is open", () => {
  const pick = (path: string) => act(() => navigateTo(path));

  it("switches from Skills to the MCP servers tab for an MCP list result", async () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=skills");
    expect(screen.getByRole("tab", { name: /^Skills/ })).toHaveAttribute("aria-selected", "true");
    pick(settingsItemPath(MCP_SERVER_LIST_ENTRIES.entry("claude-native"), "enabled"));
    const tab = screen.getByRole("tab", { name: /^MCP servers/ });
    expect(tab).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(tab).toHaveFocus());
    expect(tab.closest("[data-settings-item]")).toHaveAttribute(SETTINGS_HIGHLIGHT_ATTRIBUTE);
  });

  it("leaves an open plugin's page for an MCP list result", async () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=connections");
    selectTab("Plugins · 1");
    fireEvent.click(screen.getByTestId("catalog-row-toolkit"));
    expect(screen.getByRole("heading", { name: "toolkit" })).toBeTruthy();
    pick(settingsItemPath(MCP_SERVER_LIST_ENTRIES.entry("claude-native")));
    const tab = await screen.findByRole("tab", { name: /^MCP servers/ });
    expect(tab).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(tab).toHaveFocus());
  });

  it.each([
    ["a plugin", HARNESS_PLUGIN_ENTRIES.entry("claude-native"), /^Plugins/],
    ["a skill", HARNESS_SKILL_ENTRIES.entry("claude-native"), /^Skills/],
  ])("switches to the tab %s result is revealed through", async (_kind, entry, name) => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=settings");
    pick(settingsItemPath(entry));
    const tab = screen.getByRole("tab", { name });
    expect(tab).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(tab).toHaveFocus());
  });

  it("leaves later tab clicks to the user", async () => {
    hosts = [ONLINE];
    renderHarnesses("claude-native", "?tab=settings");
    pick(settingsItemPath(MCP_SERVER_LIST_ENTRIES.entry("claude-native")));
    await waitFor(() => expect(screen.getByRole("tab", { name: /^MCP servers/ })).toHaveFocus());
    selectTab("Skills · 1");
    expect(screen.getByRole("tab", { name: "Skills · 1" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    selectTab("Plugins · 1");
    expect(screen.getByRole("tab", { name: /^Plugins/ })).toHaveAttribute("aria-selected", "true");
  });
});

it("locks managed MCP switches", () => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      mcps: [{ id: "docs", name: "docs", harness: "claude", enabled: true, locked: true }],
    },
  };
  renderHarnesses("claude-native", "?tab=connections");
  expect(screen.getByRole("switch", { name: "Enable MCP server: docs for claude" })).toBeDisabled();
  expect(setEnabled).not.toHaveBeenCalled();
});

it.each([false, true])(
  "optimistically toggles a plugin MCP and rolls back on failure=%s",
  async (fails) => {
    hosts = [ONLINE];
    inventory = {
      ...INVENTORY,
      context: {
        ...INVENTORY.context,
        mcps: [
          {
            id: "source",
            name: "docs",
            harness: "claude",
            plugin: "toolkit",
            sourceId: "a".repeat(64),
            enabled: true,
          },
        ],
      },
    };
    const server: HostMcpServer = {
      name: "docs",
      harness: "claude",
      transport: "stdio",
      scope: "user",
      plugin: "toolkit",
      source_id: "a".repeat(64),
      enabled: true,
      locked: false,
    };
    let finish!: () => void;
    setEnabled.mockImplementation(
      () =>
        new Promise((resolve, reject) => {
          finish = () =>
            fails ? reject(new Error("offline")) : resolve({ ...server, enabled: false });
        }),
    );
    const client = renderHarnesses("claude-native", "?tab=connections");
    client.setQueryData(["host-mcp-servers", "h1"], [server]);
    fireEvent.click(screen.getByTestId("catalog-row-docs"));
    expect(screen.getByTestId("catalog-row-docs")).toHaveAttribute("aria-expanded", "true");
    const toggle = screen.getByRole("switch", { name: "Enable MCP server: docs for claude" });
    fireEvent.click(toggle);
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "false"));
    expect(toggle).toBeDisabled();
    expect(setEnabled).toHaveBeenCalledWith("h1", {
      harness: "claude",
      server: "docs",
      plugin: "toolkit",
      source_id: "a".repeat(64),
      enabled: false,
    });
    finish();
    await waitFor(() => expect(toggle).not.toBeDisabled());
    expect(
      client.getQueryData<{ enabled: boolean }[]>(["host-mcp-servers", "h1"])?.[0].enabled,
    ).toBe(fails);
    if (fails) expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("catalog-row-docs")).toHaveAttribute("aria-expanded", "false");
    expect(mcpLookups.at(-1)?.[4]).toBe(false);
  },
);

it("retains the enablement switch when tool discovery is unavailable", () => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      mcps: [{ id: "docs", name: "docs", harness: "claude", enabled: true }],
    },
  };
  mcpResult = { error: new ApiError("404", 404, null), isPending: false };
  renderHarnesses("claude-native", "?tab=connections");
  fireEvent.click(screen.getByTestId("catalog-row-docs"));
  expect(screen.getByTestId("catalog-row-docs").tagName).not.toBe("BUTTON");
  expect(screen.getByRole("switch", { name: "Enable MCP server: docs for claude" })).toBeEnabled();
});

it.each([
  [new ApiError("invalid", 422, null), "This server changed. Refresh and try again."],
  [new ApiError("host is offline", 409, "conflict"), "Host is offline."],
  [new ApiError("old", 501, null), "Update the host to turn MCP servers on or off."],
  [new ApiError("Storage is unavailable.", 502, null), "Storage is unavailable."],
  [new Error(""), "Couldn't update MCP server. Please try again."],
])("shows the MCP enablement error: %s", async (error, message) => {
  hosts = [ONLINE];
  inventory = {
    ...INVENTORY,
    context: {
      ...INVENTORY.context,
      mcps: [{ id: "docs", name: "docs", harness: "claude", enabled: true }],
    },
  };
  setEnabled.mockRejectedValue(error);
  renderHarnesses("claude-native", "?tab=connections");
  fireEvent.click(screen.getByRole("switch", { name: "Enable MCP server: docs for claude" }));
  await waitFor(() => expect(toast.error).toHaveBeenCalledWith(message));
});

it("uses AG as the Antigravity detail heading", () => {
  hosts = [ONLINE];
  renderHarnesses("antigravity-native");
  expect(screen.getByRole("heading", { name: "AG" })).toBeInTheDocument();
});
