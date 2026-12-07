import type * as LabelsModule from "@/lib/agentLabels";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { RegistryItem } from "@/hooks/useAgentRegistry";
import { readAgentBadgePreferences } from "@/lib/agentBadgePreferences";
import type { CustomAgent, CustomAgentDetail, CustomAgentMember } from "@/lib/customAgentsApi";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AgentBadgeDisplaySetting, LegacyAgentDetail } from "./AgentsSettings";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

vi.mock("@/pages/settings/AgentDetailPreferences", () => ({
  AgentPickerVisibility: () => null,
  InstalledAgentPreferences: () => null,
}));

const mocks = vi.hoisted(() => ({
  available: undefined as AvailableAgent[] | undefined,
  availableLoading: false,
  availablePlaceholder: false,
  availableError: null as Error | null,
  registryItems: [] as RegistryItem[],
  catalog: [] as CustomAgent[],
  catalogLoading: false,
  catalogError: null as Error | null,
  refetch: vi.fn(),
  createCustomAgent: vi.fn(),
  deleteCustomAgent: vi.fn(),
  duplicateBuiltinAgent: vi.fn(),
  getCustomAgent: vi.fn(),
  importCustomAgent: vi.fn(),
  updateCustomAgent: vi.fn(),
  buildAgentBundle: vi.fn(),
  queueUserPreferencePatch: vi.fn(),
}));

vi.mock("@/hooks/useAgentRegistry", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useAgentRegistry: () => ({
    items: mocks.registryItems,
    legacyLabels: {},
    legacyProducts: {},
    isLoading: false,
    isError: false,
    retry: vi.fn(),
  }),
}));

vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: () => ({
    data: mocks.available,
    isLoading: mocks.availableLoading,
    isPlaceholderData: mocks.availablePlaceholder,
    error: mocks.availableError,
  }),
}));

vi.mock("@/lib/customAgentsApi", () => ({
  CUSTOM_AGENTS_QUERY_KEY: ["custom-agents"],
  useCustomAgents: () => ({
    data: mocks.catalog,
    isLoading: mocks.catalogLoading,
    error: mocks.catalogError,
    refetch: mocks.refetch,
  }),
  createCustomAgent: mocks.createCustomAgent,
  customAgentForPicker: (agent: CustomAgent) => ({
    id: agent.id,
    name: agent.name,
    display_name: agent.name,
    description: agent.description,
    harness: agent.harness,
    skills: [],
    builtin: false,
    created_at: agent.created_at,
  }),
  deleteCustomAgent: mocks.deleteCustomAgent,
  duplicateBuiltinAgent: mocks.duplicateBuiltinAgent,
  getCustomAgent: mocks.getCustomAgent,
  importCustomAgent: mocks.importCustomAgent,
  updateCustomAgent: mocks.updateCustomAgent,
}));

vi.mock("@/lib/agentBundle", () => ({ buildAgentBundle: mocks.buildAgentBundle }));
vi.mock("@/lib/userPreferencesSync", () => ({
  queueUserPreferencePatch: mocks.queueUserPreferencePatch,
}));
vi.mock("@/lib/agentLabels", async (original) => ({
  ...(await original<typeof LabelsModule>()),
  BRAIN_HARNESS_LABELS: { "claude-sdk": "Claude SDK" },
  useBrainHarnessLabels: () => ({ "claude-sdk": "Claude SDK" }),
}));
vi.mock("@/hooks/useHosts", () => ({
  useNewChatHostId: () => null,
  useHosts: () => ({ data: [] }),
  useHostModelOptions: () => ({ data: undefined }),
}));
vi.mock("@/lib/analytics", () => ({
  useOmnigentAnalytics: () => ({ trackValueChange: vi.fn() }),
}));
vi.mock("@/hooks/useSuppressBrowserView", () => ({ SuppressBrowserView: () => null }));

const builtin: AvailableAgent = {
  id: "ag_builtin_codex_sdk",
  name: "codex-sdk",
  display_name: "Codex SDK",
  description: "Codex chat agent",
  harness: "codex",
  skills: [],
  builtin: true,
  created_at: 1,
};

const custom: CustomAgent = {
  id: "ca_custom_reviewer",
  name: "Reviewer",
  description: "Reviews changes",
  harness: "codex",
  // The editor's lead requires a model (the omnigent executor rejects a root
  // without one), and this fixture drives the editor's Save.
  model: "opus",
  members: null,
  version: 3,
  created_at: 2,
  updated_at: null,
};

const customDetail: CustomAgentDetail = {
  ...custom,
  instructions: "Review carefully.",
};

const importable: AvailableAgent = {
  id: "ag_session_writer",
  name: "writer",
  display_name: "Writer",
  description: "Writes release notes",
  harness: "codex",
  skills: [],
  sessionId: "session_writer",
};

const leadMember: CustomAgentMember = {
  name: "polly",
  description: "Plans the work",
  harness: "claude-sdk",
  model: "opus",
  reasoning_effort: null,
  lead: true,
};

const builtinPolly: AvailableAgent = {
  id: "ag_builtin_polly",
  name: "polly",
  display_name: "Polly",
  description: "Multi-agent coding",
  harness: "claude-sdk",
  skills: [],
  builtin: true,
  members: [
    leadMember,
    {
      name: "codex",
      description: "Writes code",
      harness: "codex-native",
      model: null,
      reasoning_effort: "high",
      lead: false,
    },
    { ...leadMember, name: "reviewer", model: "sonnet", lead: false },
  ],
};

const builtinDebby: AvailableAgent = {
  id: "ag_builtin_debby",
  name: "debby",
  display_name: "Debby",
  description: "Multi-agent debate",
  harness: "claude-sdk",
  skills: [],
  builtin: true,
  members: [{ ...leadMember, name: "debby" }],
};

function Destination() {
  const { pathname, state } = useLocation();
  return (
    <output>
      {pathname}
      {state?.editSavedAgent ? " (edit)" : ""}
    </output>
  );
}

function renderDetail(agent: AvailableAgent | CustomAgent) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <MemoryRouter>
          <Routes>
            <Route
              path="/"
              element={
                <>
                  <LegacyAgentDetail
                    {...("display_name" in agent ? { available: agent } : { saved: agent })}
                  />
                  <AgentBadgeDisplaySetting />
                </>
              }
            />
            <Route path="*" element={<Destination />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  mocks.available = [builtin, builtinPolly, builtinDebby, importable];
  mocks.availablePlaceholder = false;
  mocks.catalog = [custom];
  mocks.getCustomAgent.mockResolvedValue(customDetail);
  mocks.updateCustomAgent.mockResolvedValue(customDetail);
  mocks.deleteCustomAgent.mockResolvedValue(undefined);
  mocks.duplicateBuiltinAgent.mockResolvedValue(customDetail);
  mocks.importCustomAgent.mockResolvedValue(customDetail);
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.clearAllMocks();
});

describe("Agent detail management", () => {
  it("edits a badge by catalog ID and toggles badge display without changing it", async () => {
    renderDetail(builtinPolly);
    fireEvent.click(screen.getByRole("button", { name: "Edit badge" }));
    fireEvent.click(await screen.findByRole("switch", { name: "Show badge" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Badge text" }), {
      target: { value: "P" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(screen.getByTestId("agent-name-badge")).toHaveTextContent("P");
    fireEvent.click(screen.getByRole("switch", { name: "Show Agent badges" }));
    expect(screen.queryByTestId("agent-name-badge")).toBeNull();
    expect(readAgentBadgePreferences().entries[builtinPolly.id]?.label).toBe("P");
  });

  it("edits a saved agent through the roster editor and confirms deletion", async () => {
    renderDetail(custom);
    fireEvent.click(screen.getByRole("button", { name: "Edit agent" }));
    const dialog = await screen.findByRole("dialog");
    const name = await within(dialog).findByRole("textbox", { name: "Name" });
    fireEvent.change(name, { target: { value: "Release reviewer" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(mocks.updateCustomAgent).toHaveBeenCalledWith(
        custom.id,
        expect.objectContaining({ name: "Release reviewer", version: custom.version }),
      ),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Pin Reviewer" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete Agent" }));
    const deletion = await screen.findByRole("dialog");
    expect(mocks.deleteCustomAgent).not.toHaveBeenCalled();
    fireEvent.click(within(deletion).getByRole("button", { name: "Delete Agent" }));
    expect(await screen.findByText("/settings/agents")).toBeVisible();
    expect(mocks.deleteCustomAgent).toHaveBeenCalledWith(custom.id);
    expect(JSON.parse(localStorage.getItem("omnigent:agent-pins")!).ids).not.toContain(custom.id);
  });

  it("shows a built-in roster and opens its duplicate's editor", async () => {
    const copy = { ...customDetail, id: "ca_polly_copy" };
    mocks.duplicateBuiltinAgent.mockResolvedValue(copy);
    renderDetail(builtinPolly);
    fireEvent.click(screen.getByRole("button", { name: "View" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Members: 3" }));
    const details = screen.getByRole("textbox", { name: "Search Members" }).parentElement!;
    expect(
      within(details)
        .getAllByText(/^(polly|codex|reviewer) ·/)
        .map((row) => row.textContent),
    ).toEqual([
      "polly · Lead · Claude SDK · opus",
      "codex · Codex · Default · high",
      "reviewer · Claude SDK · sonnet",
    ]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Duplicate to edit" }));
    expect(await screen.findByText("/settings/agents/custom/ca_polly_copy (edit)")).toBeVisible();
    expect(mocks.duplicateBuiltinAgent).toHaveBeenCalledWith(builtinPolly.id);
  });

  it("imports a session's agent from its own detail page", async () => {
    renderDetail(importable);
    fireEvent.click(screen.getByRole("button", { name: "Import from session" }));
    expect(await screen.findByText(`/settings/agents/custom/${custom.id}`)).toBeVisible();
    expect(mocks.importCustomAgent).toHaveBeenCalledWith(importable.sessionId);
  });

  it("leaves the saved pin set untouched while picker data is partial", () => {
    const saved = { ids: [custom.id, builtinPolly.id] };
    localStorage.setItem("omnigent:agent-pins", JSON.stringify(saved));
    mocks.availablePlaceholder = true;
    renderDetail(custom);
    expect(screen.queryByRole("button", { name: "Unpin Reviewer" })).toBeNull();
    expect(JSON.parse(localStorage.getItem("omnigent:agent-pins")!)).toEqual(saved);
  });
});
