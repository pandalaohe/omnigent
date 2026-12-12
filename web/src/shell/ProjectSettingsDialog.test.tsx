import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";

import type * as AgentLabelsModule from "@/lib/agentLabels";
import { ProjectSettingsDialog } from "./ProjectSettingsDialog";
import { readCallingDefaults } from "@/lib/callingDefaults";
import { writeAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import {
  createProject,
  deleteProjectEntry,
  getProject,
  getProjectCollaboration,
  getProjectHostRoots,
  listProjects,
  listProjectEntries,
  patchProjectCallingDefaults,
  putProjectEntry,
  updateProjectConfig,
} from "@/lib/projectsApi";
import { TooltipProvider } from "@/components/ui/tooltip";

const harnessCapabilitiesMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/agentLabels", async (original) => ({
  ...(await original<typeof AgentLabelsModule>()),
  useHarnessCapabilities: harnessCapabilitiesMock,
}));

vi.mock("@/lib/projectsApi", () => ({
  createProject: vi.fn(),
  deleteProjectEntry: vi.fn(),
  getProject: vi.fn(),
  getProjectCollaboration: vi.fn(),
  getProjectHostRoots: vi.fn(),
  listProjects: vi.fn(),
  listProjectEntries: vi.fn(),
  patchProjectCallingDefaults: vi.fn(),
  putProjectEntry: vi.fn(),
  putProjectRepository: vi.fn(),
  deleteProjectRepository: vi.fn(),
  putProjectHostBinding: vi.fn(),
  deleteProjectHostBinding: vi.fn(),
  verifyProjectHostBinding: vi.fn(),
  updateProjectConfig: vi.fn(),
}));
// Hoisted so the vi.mock factory below can reference it; per-test overrides
// let cases control the host list, the agent catalog, and the server info
// (the defaults are set in beforeEach).
const {
  hostsMock,
  availableAgentsMock,
  hostModelOptionsMock,
  serverInfoMock,
  workspacePickerPropsMock,
  listCatalogsMock,
  syncCatalogsMock,
} = vi.hoisted(() => ({
  hostsMock: vi.fn(),
  availableAgentsMock: vi.fn(),
  hostModelOptionsMock: vi.fn(),
  serverInfoMock: vi.fn(),
  workspacePickerPropsMock: vi.fn(),
  listCatalogsMock: vi.fn(),
  syncCatalogsMock: vi.fn(),
}));
vi.mock("@/lib/callingDefaultsApi", () => ({
  listCallingDefaultCatalogs: () => listCatalogsMock(),
  syncCallingDefaults: (options: unknown) => syncCatalogsMock(options),
}));
const LAPTOP = {
  host_id: "h1",
  name: "Laptop",
  owner: "me",
  status: "online",
  default_workspace: "/opt/work/Projects",
};
const DESKTOP = {
  host_id: "h2",
  name: "Desktop",
  owner: "me",
  status: "online",
  default_workspace: null,
};
const SERVER = {
  host_id: "h3",
  name: "Build server",
  owner: "me",
  status: "offline",
  default_workspace: null,
};
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => hostsMock(),
  useHostModelOptions: hostModelOptionsMock,
}));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: availableAgentsMock,
  // The reused agent picker prefetches details on open; no-op in the dialog test.
  prefetchAvailableAgentDetails: vi.fn(),
}));

function pickerAgent(overrides: Record<string, unknown> = {}) {
  return {
    id: "ag_1",
    name: "hello",
    display_name: "Hello",
    description: null,
    harness: "claude-sdk",
    skills: [],
    ...overrides,
  };
}
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: serverInfoMock,
}));
// The filesystem browser owns its own data-fetching; stub its explicit commit
// action so this suite can drive the shared dialog without filesystem plumbing.
vi.mock("./WorkspacePicker", () => ({
  isNavigablePath: (p: string) => p.startsWith("/"),
  HostWorkspacePicker: (props: { onSelect: (p: string) => void }) => {
    workspacePickerPropsMock(props);
    return (
      <div data-testid="mock-workspace-picker">
        <button type="button" onClick={() => props.onSelect("/picked/dir")}>
          pick dir
        </button>
      </div>
    );
  },
}));
// The Code section owns its own data-fetching; stub it so this suite can
// assert the dialog mounts it without wiring the whole code API surface.
vi.mock("./ProjectCodeSection", () => ({
  ProjectCodeSection: ({ projectId }: { projectId: string }) => (
    <div data-testid="project-code-section" data-project-id={projectId} />
  ),
}));

const getProjectMock = vi.mocked(getProject);
const getCollaborationMock = vi.mocked(getProjectCollaboration);
const getHostRootsMock = vi.mocked(getProjectHostRoots);
const updateMock = vi.mocked(updateProjectConfig);
const createMock = vi.mocked(createProject);
const listEntriesMock = vi.mocked(listProjectEntries);
const listProjectsMock = vi.mocked(listProjects);
const patchDefaultsMock = vi.mocked(patchProjectCallingDefaults);
const putEntryMock = vi.mocked(putProjectEntry);
const deleteEntryMock = vi.mocked(deleteProjectEntry);

function entry(hostId: string, workspace: string) {
  return { host_id: hostId, workspace, updated_at: null };
}

async function pickOption(triggerTestId: string, optionName: string) {
  const target = screen.getByTestId(triggerTestId);
  const trigger = target.matches('[role="combobox"]')
    ? target
    : (target.querySelector<HTMLElement>('[role="combobox"]') ?? target);
  if (trigger instanceof HTMLInputElement) {
    const user = userEvent.setup();
    await user.click(trigger);
    await user.clear(trigger);
    fireEvent.change(trigger, { target: { value: optionName } });
    await user.click(await screen.findByRole("option", { name: optionName }));
    await waitFor(() => {
      expect(trigger).toHaveAttribute("aria-expanded", "false");
      expect(trigger).toHaveValue(optionName);
    });
  } else {
    fireEvent.click(trigger);
    fireEvent.click(await screen.findByRole("option", { name: optionName }));
  }
}

function expectPickerLabel(triggerTestId: string, label: string) {
  const target = screen.getByTestId(triggerTestId);
  const input = target.querySelector<HTMLInputElement>('input[role="combobox"]');
  if (input) expect(input).toHaveValue(label);
  else expect(target).toHaveTextContent(label);
}

async function openHarnessAction(testId: string) {
  const trigger = await screen.findByTestId(testId.replace(/host-(copy|master)-/, "host-more-"));
  fireEvent.keyDown(trigger, { key: "Enter" });
  return screen.findByTestId(testId);
}

function catalogRow(hostId: string, harness: string, models: Record<string, unknown>[]) {
  return { host_id: hostId, harness, models, fetched_at: 1_700_000_000, stale: false, error: null };
}

/** Force the max-md breakpoint on, so the dialog renders its accordion. */
function useMobileViewport(): () => void {
  const original = window.matchMedia;
  window.matchMedia = ((query: string) => ({
    matches: query === "(max-width: 1180.98px)" || query === "(max-width: 767.98px)",
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
  return () => {
    window.matchMedia = original;
  };
}

function renderDialog(projectId: string | null = "p_1", onOpenChangeSpy?: (open: boolean) => void) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onOpenChange = onOpenChangeSpy ?? vi.fn();
  const view = (open: boolean, pid: string | null = projectId, projectName = "Work") => (
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ProjectSettingsDialog
          open={open}
          onOpenChange={onOpenChange}
          projectId={pid}
          projectName={projectName}
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  const result = render(view(true));
  return {
    ...result,
    client,
    onOpenChange,
    rerenderOpen: (open: boolean) => result.rerender(view(open)),
    rerenderProject: (pid: string | null) => result.rerender(view(true, pid)),
    rerenderLabel: (name: string) => result.rerender(view(true, null, name)),
  };
}

beforeEach(() => {
  harnessCapabilitiesMock.mockReturnValue({});
  getProjectMock.mockReset();
  getCollaborationMock.mockReset();
  getCollaborationMock.mockResolvedValue({ repositories: [], bindings: [], problems: [] });
  getHostRootsMock.mockReset();
  updateMock.mockReset();
  createMock.mockReset();
  listEntriesMock.mockReset();
  listProjectsMock.mockReset();
  patchDefaultsMock.mockReset();
  putEntryMock.mockReset();
  deleteEntryMock.mockReset();
  hostsMock.mockReset();
  availableAgentsMock.mockReset();
  hostModelOptionsMock.mockReset();
  serverInfoMock.mockReset();
  workspacePickerPropsMock.mockReset();
  listCatalogsMock.mockReset();
  syncCatalogsMock.mockReset();
  hostsMock.mockReturnValue({ data: [LAPTOP] });
  availableAgentsMock.mockReturnValue({ data: [pickerAgent()] });
  hostModelOptionsMock.mockReturnValue({ data: [] });
  listCatalogsMock.mockResolvedValue([]);
  syncCatalogsMock.mockResolvedValue([]);
  serverInfoMock.mockReturnValue({
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    features: {},
  });
  listEntriesMock.mockResolvedValue([]);
  listProjectsMock.mockResolvedValue([]);
  window.localStorage.removeItem("omnigent:calling-defaults");
  putEntryMock.mockImplementation(async (_id, hostId, workspace) => entry(hostId, workspace));
  deleteEntryMock.mockResolvedValue(undefined);
  updateMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
  getHostRootsMock.mockResolvedValue({
    roots: [],
    default_host_id: null,
    default_host_reason: "none",
  });
});

afterEach(() => {
  cleanup();
  localStorage.clear();
});

it("retains the first-entry agent initialization when saving the project draft", async () => {
  getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h3" } });
  putEntryMock.mockResolvedValue({
    ...entry("h3", "/opt/work/example"),
    host_agent_id: "ag_1",
  });
  renderDialog();
  fireEvent.change(await screen.findByTestId("project-settings-entry-path-h3"), {
    target: { value: "/opt/work/example" },
  });
  fireEvent.click(screen.getByTestId("project-settings-save"));
  await waitFor(() =>
    expect(updateMock).toHaveBeenCalledWith(
      "p_1",
      expect.objectContaining({ calling_defaults: { h3: { agent_id: "ag_1" } } }),
    ),
  );
});

it("keeps a saved entry's unusable-template notice visible", async () => {
  getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h3" } });
  putEntryMock.mockResolvedValue({
    ...entry("h3", "/opt/work/example"),
    initialization_notice: "Template unavailable; using project defaults.",
  });
  const { onOpenChange } = renderDialog();
  fireEvent.change(await screen.findByTestId("project-settings-entry-path-h3"), {
    target: { value: "/opt/work/example" },
  });
  fireEvent.click(screen.getByTestId("project-settings-save"));
  await waitFor(() => expect(updateMock).toHaveBeenCalled());
  expect(screen.getByRole("alert")).toHaveTextContent("Template unavailable");
  expect(onOpenChange).not.toHaveBeenCalledWith(false);
});

it("retains the initialized agent after a committed entry PUT loses its response", async () => {
  getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h3" } });
  putEntryMock.mockRejectedValueOnce(new Error("Connection lost")).mockResolvedValue({
    ...entry("h3", "/opt/work/example"),
    host_agent_id: "ag_1",
  });
  renderDialog();
  fireEvent.change(await screen.findByTestId("project-settings-entry-path-h3"), {
    target: { value: "/opt/work/example" },
  });
  fireEvent.click(screen.getByTestId("project-settings-save"));
  await screen.findByText("Connection lost");
  expect(updateMock).not.toHaveBeenCalled();
  fireEvent.click(screen.getByTestId("project-settings-save"));
  await waitFor(() =>
    expect(updateMock).toHaveBeenCalledWith(
      "p_1",
      expect.objectContaining({ calling_defaults: { h3: { agent_id: "ag_1" } } }),
    ),
  );
});

it("shows a config save failure alongside a template fallback notice", async () => {
  getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h3" } });
  putEntryMock.mockResolvedValue({
    ...entry("h3", "/opt/work/example"),
    initialization_notice: "Template unavailable; using project defaults.",
  });
  updateMock.mockRejectedValue(new Error("Config save failed"));
  const { onOpenChange } = renderDialog();
  fireEvent.change(await screen.findByTestId("project-settings-entry-path-h3"), {
    target: { value: "/opt/work/example" },
  });
  fireEvent.click(screen.getByTestId("project-settings-save"));
  await screen.findByText("Config save failed");
  expect(screen.getByText("Template unavailable; using project defaults.")).toBeVisible();
  expect(onOpenChange).not.toHaveBeenCalledWith(false);
});

it("keeps an explicit host Agent clear when registering its first directory", async () => {
  hostsMock.mockReturnValue({ data: [{ ...LAPTOP, status: "offline" }] });
  getProjectMock.mockResolvedValue({
    id: "p_1",
    name: "Work",
    config: {
      calling_defaults: { h1: { agent_id: "ag_1" } },
    },
  });
  putEntryMock.mockResolvedValue({ ...entry("h1", "/opt/work/example"), host_agent_id: "ag_1" });
  renderDialog();
  await screen.findByTestId("project-settings-host-agent-h1");
  await pickOption("project-settings-host-agent-h1", "No project agent set");
  fireEvent.change(screen.getByTestId("project-settings-entry-path-h1"), {
    target: { value: "/opt/work/example" },
  });
  fireEvent.click(screen.getByTestId("project-settings-save"));
  await waitFor(() => expect(updateMock).toHaveBeenCalledWith("p_1", {}));
});

describe("ProjectSettingsDialog", () => {
  it.each(["Session defaults", "Code"])(
    "confirms a save from %s without closing or switching tabs",
    async (tabName) => {
      getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
      const { onOpenChange } = renderDialog();
      const save = screen.getByTestId("project-settings-save");
      await waitFor(() => expect(save).toBeEnabled());
      const tab = screen.getByRole("tab", { name: tabName });
      fireEvent.mouseDown(tab, { button: 0 });
      expect(screen.queryByText("Saved", { exact: true })).not.toBeInTheDocument();

      fireEvent.click(save);

      expect(await screen.findByText("Saved", { exact: true })).toHaveAttribute("role", "status");
      expect(tab).toHaveAttribute("aria-selected", "true");
      expect(onOpenChange).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: /^Close$/ }));
      expect(onOpenChange).toHaveBeenCalledExactlyOnceWith(false);
    },
  );

  it("keeps inheritance when the account default refreshes during editing", async () => {
    writeAlwaysUseWorktree(false);
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
    act(() => writeAlwaysUseWorktree(true));
    expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
      "data-state",
      "checked",
    );
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith("p_1", {}));
    writeAlwaysUseWorktree(false);
  });

  it("shows a Code-page configuration save failure visibly", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    updateMock.mockRejectedValue(new Error("Could not save settings"));
    const { onOpenChange } = renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Code" }), { button: 0 });
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    expect(await screen.findByRole("alert")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("Could not save settings");
    expect(screen.queryByText("Saved", { exact: true })).not.toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
  });
  it("saves a real project's entry before updating its default-host mirror", async () => {
    hostsMock.mockReturnValue({ data: [SERVER] });
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h3" } });
    renderDialog();
    const folder = await screen.findByTestId("project-settings-entry-path-h3");
    fireEvent.change(folder, { target: { value: "/opt/work/omnigent/fork/wt" } });
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        host_id: "h3",
        workspace: "/opt/work/omnigent/fork/wt",
      }),
    );
    expect(putEntryMock).toHaveBeenCalledWith("p_1", "h3", "/opt/work/omnigent/fork/wt");
    expect(putEntryMock.mock.invocationCallOrder[0]).toBeLessThan(
      updateMock.mock.invocationCallOrder[0]!,
    );
    expect(createMock).not.toHaveBeenCalled();
  });

  it("keeps a failed real-project entry save open without updating defaults", async () => {
    hostsMock.mockReturnValue({ data: [SERVER] });
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h3" } });
    putEntryMock.mockRejectedValue(new Error("folder is not available"));
    const onOpenChange = vi.fn();
    renderDialog("p_1", onOpenChange);
    const folder = await screen.findByTestId("project-settings-entry-path-h3");
    fireEvent.change(folder, { target: { value: "/opt/work/omnigent/fork/wt" } });
    fireEvent.click(screen.getByTestId("project-settings-save"));
    expect(await screen.findByTestId("project-settings-entry-error-h3")).toHaveTextContent(
      "folder is not available",
    );
    expect(updateMock).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });
  it("seeds fields from the project's stored config", async () => {
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { use_worktree: true },
    });
    renderDialog();
    // use_worktree:true was stored → toggle seeds ON once the fetch settles.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
        "data-state",
        "checked",
      ),
    );
    // No entries and no config workspace → no directory rows seeded; the empty
    // state offers the Add host control.
    expect(screen.getByTestId("project-settings-directories-empty")).toBeInTheDocument();
  });

  it("saves only the fields that are set (unset slots omitted)", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    // Wait for the config fetch to settle (Save enabled) so the seeding effect
    // has run before we interact — otherwise the seed would clobber our change.
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    // Turn the worktree default ON — the only field touched.
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    expect(updateMock).toHaveBeenCalledWith("p_1", { use_worktree: true });
  });

  it("preserves the project icon when saving settings", async () => {
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { icon: "🔥", use_worktree: true },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
        "data-state",
        "checked",
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", { icon: "🔥", use_worktree: true }),
    );
  });

  it("stores nothing for the worktree toggle when left at its default (OFF)", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    // Leave the toggle OFF (default) → config clears to {} (use_worktree absent).
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith("p_1", {}));
  });

  it("shows the base-branch field only when the worktree default is on, and saves it", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    // Base branch is hidden while the worktree default is OFF (nothing to fork).
    expect(screen.queryByTestId("project-settings-base-branch")).not.toBeInTheDocument();

    // Turning the worktree default ON reveals the base-branch field.
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    const input = screen.getByTestId("project-settings-base-branch");
    fireEvent.change(input, { target: { value: "  main  " } });
    fireEvent.click(screen.getByTestId("project-settings-save"));

    // Trimmed and stored alongside the worktree default.
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", { use_worktree: true, base_branch: "main" }),
    );
  });

  it("drops the base branch when the worktree default is off", async () => {
    // A base branch stored from an earlier ON state must not linger as an
    // invisible default once the worktree toggle is turned back off.
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { use_worktree: true, base_branch: "develop" },
    });
    renderDialog();
    // Seeded ON → the base-branch field shows its stored value.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-base-branch")).toHaveValue("develop"),
    );
    // Turn the worktree default OFF → base branch drops, config clears to {}.
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith("p_1", {}));
  });

  it("hides the sandbox option when managed sandboxes are disabled", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    // The online host is offered, but no "Sandbox" option (managed sandboxes off).
    expect(screen.getAllByText("Laptop").length).toBeGreaterThan(0);
    expect(screen.queryByText(/Sandbox/)).not.toBeInTheDocument();
  });

  it("promotes a label-only folder (id=null) on save via createProject", async () => {
    createMock.mockResolvedValue({ id: "p_new", name: "Work" });
    updateMock.mockImplementation(async (id, config) => ({ id, name: "Work", config }));
    renderDialog(null);
    // No fetch for a label-only folder (nothing to read).
    expect(getProjectMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));

    expect(await screen.findByText("Saved", { exact: true })).toBeInTheDocument();
    expect(createMock).toHaveBeenCalledWith("Work");
    expect(updateMock).toHaveBeenCalledWith("p_new", { use_worktree: true });

    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(updateMock).toHaveBeenLastCalledWith("p_new", {}));
    expect(createMock).toHaveBeenCalledTimes(1);
  });

  it("does not reuse a promoted id after switching to a different label-only folder", async () => {
    createMock
      .mockResolvedValueOnce({ id: "p_work", name: "Work" })
      .mockResolvedValueOnce({ id: "p_home", name: "Home" });
    updateMock.mockImplementation(async (id, config) => ({
      id,
      name: id === "p_work" ? "Work" : "Home",
      config,
    }));
    const dialog = renderDialog(null);
    const save = () => fireEvent.click(screen.getByTestId("project-settings-save"));
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    save();
    await screen.findByText("Saved", { exact: true });

    dialog.rerenderLabel("Home");
    save();
    await waitFor(() => expect(updateMock).toHaveBeenLastCalledWith("p_home", {}));
    expect(createMock).toHaveBeenNthCalledWith(2, "Home");
  });

  it("keeps an Agent clear on the next save after promoting a label-only folder", async () => {
    hostsMock.mockReturnValue({ data: [{ ...LAPTOP, status: "offline" }] });
    availableAgentsMock.mockReturnValue({
      data: [pickerAgent({ id: "ca_example", harness: null })],
    });
    createMock.mockResolvedValue({ id: "p_new", name: "Work" });
    updateMock.mockImplementation(async (id, config) => ({ id, name: "Work", config }));
    putEntryMock.mockResolvedValue({
      ...entry("h1", "/opt/work/example"),
      host_agent_id: "ca_example",
    });
    renderDialog(null);
    fireEvent.click(screen.getByTestId("project-settings-add-host"));
    fireEvent.click(screen.getByRole("option", { name: "Laptop" }));
    await pickOption("project-settings-host-agent-h1", "Hello");
    const save = screen.getByTestId("project-settings-save");
    fireEvent.click(save);
    await screen.findByText("Saved", { exact: true });
    expect(updateMock).toHaveBeenLastCalledWith("p_new", {
      calling_defaults: { h1: { agent_id: "ca_example" } },
    });
    expect(putEntryMock).not.toHaveBeenCalled();

    await pickOption("project-settings-host-agent-h1", "No project agent set");
    fireEvent.change(screen.getByTestId("project-settings-entry-path-h1"), {
      target: { value: "/opt/work/example" },
    });
    fireEvent.click(save);
    await waitFor(() => expect(updateMock).toHaveBeenLastCalledWith("p_new", {}));
  });

  it("persists host, workspace, and agent from a seeded config on save", async () => {
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/repo", agent_id: "ag_1" },
    });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    // The legacy workspace is promoted to an entry and kept in the mirror.
    expect(screen.getByTestId("project-settings-entry-h1")).toHaveTextContent("/repo");
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        host_id: "h1",
        workspace: "/repo",
        agent_id: "ag_1",
      }),
    );
    expect(putEntryMock).toHaveBeenCalledWith("p_1", "h1", "/repo");
    expect(deleteEntryMock).not.toHaveBeenCalled();
  });

  it("loads one project-directory row per host from the entries API", async () => {
    hostsMock.mockReturnValue({ data: [LAPTOP, DESKTOP] });
    listEntriesMock.mockResolvedValue([entry("h1", "/repo/one"), entry("h2", "/repo/two")]);
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();

    await waitFor(() =>
      expect(screen.getByTestId("project-settings-entry-h1")).toHaveTextContent("Laptop"),
    );
    expect(screen.getByTestId("project-settings-entry-h1")).toHaveTextContent("/repo/one");
    expect(screen.getByTestId("project-settings-entry-h2")).toHaveTextContent("Desktop");
    expect(screen.getByTestId("project-settings-entry-h2")).toHaveTextContent("/repo/two");
    // Both hosts already have a row → nothing left to add.
    expect(screen.queryByTestId("project-settings-add-host")).not.toBeInTheDocument();
  });

  it("keeps a stored config workspace when the default host has no folder (scenario 15)", async () => {
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/legacy/repo" },
    });
    renderDialog();

    // The legacy config workspace still shows as a row on the default host.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-entry-h1")).toHaveTextContent("/legacy/repo"),
    );
    fireEvent.click(screen.getByTestId("project-settings-save"));
    // Save promotes the legacy workspace to the default host's entry.
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        host_id: "h1",
        workspace: "/legacy/repo",
      }),
    );
    expect(putEntryMock).toHaveBeenCalledWith("p_1", "h1", "/legacy/repo");
    expect(deleteEntryMock).not.toHaveBeenCalled();
  });

  it("stops at the first directory error and writes no config for a label-only folder", async () => {
    hostsMock.mockReturnValue({ data: [LAPTOP, SERVER] });
    createMock.mockResolvedValue({ id: "p_new", name: "Work" });
    const onOpenChange = vi.fn();
    // The first PUT fails (offline host) — no config must be written.
    putEntryMock.mockRejectedValue(new Error("host is offline"));
    renderDialog(null, onOpenChange);

    fireEvent.click(screen.getByTestId("project-settings-add-host"));
    fireEvent.click(screen.getByRole("option", { name: "Build server" }));
    fireEvent.change(screen.getByTestId("project-settings-entry-path-h3"), {
      target: { value: "/srv/repo" },
    });
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(screen.getByTestId("project-settings-entry-error-h3")).toHaveTextContent(
        "host is offline",
      ),
    );
    expect(updateMock).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });

  it("promotes a label-only folder first, then PUTs the entry with the new id (scenario 26)", async () => {
    hostsMock.mockReturnValue({ data: [LAPTOP, SERVER] });
    createMock.mockResolvedValue({ id: "p_new", name: "Work" });
    renderDialog(null);
    // No fetch for a label-only folder (nothing to read).
    expect(getProjectMock).not.toHaveBeenCalled();

    // Add the offline host and type its directory — no first-class project id
    // exists yet, so the entry PUT can only run after the create.
    fireEvent.click(screen.getByTestId("project-settings-add-host"));
    fireEvent.click(screen.getByRole("option", { name: "Build server" }));
    fireEvent.change(screen.getByTestId("project-settings-entry-path-h3"), {
      target: { value: "/srv/work" },
    });
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() => expect(createMock).toHaveBeenCalledWith("Work"));
    expect(putEntryMock).toHaveBeenCalledWith("p_new", "h3", "/srv/work");
    expect(updateMock).toHaveBeenCalledWith("p_new", {});
    const order = (mock: { mock: { invocationCallOrder: number[] } }) =>
      mock.mock.invocationCallOrder[0];
    expect(order(createMock)).toBeLessThan(order(putEntryMock));
    expect(order(putEntryMock)).toBeLessThan(order(updateMock));
  });

  it("keeps a failed post-bind warning after a label-only folder is promoted", async () => {
    hostsMock.mockReturnValue({ data: [LAPTOP, SERVER] });
    createMock.mockResolvedValue({ id: "p_new", name: "Work" });
    getProjectMock.mockResolvedValue({ id: "p_new", name: "Work", config: {} });
    listEntriesMock.mockResolvedValue([entry("h3", "/srv/work")]);
    putEntryMock.mockResolvedValue({
      ...entry("h3", "/srv/work"),
      post_bind: { status: "failed", error: "boom", exit_code: 1, output: null },
    });
    const { rerenderProject } = renderDialog(null);

    fireEvent.click(screen.getByTestId("project-settings-add-host"));
    fireEvent.click(screen.getByRole("option", { name: "Build server" }));
    fireEvent.change(screen.getByTestId("project-settings-entry-path-h3"), {
      target: { value: "/srv/work" },
    });
    fireEvent.click(screen.getByTestId("project-settings-save"));

    const warning = "Directory saved; host setup command failed: boom (exit code 1)";
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-entry-post-bind-h3")).toHaveTextContent(warning),
    );

    // Promotion retains both the warning and the editable entry folder.
    rerenderProject("p_new");
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-entry-post-bind-h3")).toHaveTextContent(warning),
    );
    expect(screen.getByTestId("project-settings-entry-path-h3")).toBeInTheDocument();
    expect(screen.queryByTestId("project-settings-entry-browse-h3")).not.toBeInTheDocument();
  });

  it("opens a row's directory dialog and commits the confirmed path (label-only folder)", async () => {
    createMock.mockResolvedValue({ id: "p_new", name: "Work" });
    renderDialog(null);

    // Add the online host, make it the default, then open the shared dialog
    // against its row; confirming updates the trigger label.
    fireEvent.click(screen.getByTestId("project-settings-add-host"));
    fireEvent.click(await screen.findByRole("option", { name: "Laptop" }));
    await pickOption("project-settings-host", "Laptop");
    fireEvent.click(screen.getByTestId("project-settings-entry-browse-h1"));
    expect(screen.getByTestId("mock-workspace-picker")).toBeInTheDocument();
    expect(workspacePickerPropsMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ hostId: "h1" }),
    );
    fireEvent.click(screen.getByText("pick dir"));
    expect(screen.getByTestId("project-settings-entry-browse-h1")).toHaveTextContent("/picked/dir");

    expect(screen.queryByTestId("mock-workspace-picker")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(putEntryMock).toHaveBeenCalledWith("p_new", "h1", "/picked/dir"));
    expect(updateMock).toHaveBeenCalledWith("p_new", { host_id: "h1", workspace: "/picked/dir" });
  });

  it("blocks Save (does not clear defaults) when the config load fails", async () => {
    // A transient GET failure must NOT be read as "no config" — otherwise
    // saving the blank draft would send `{}` and wipe the stored defaults.
    getProjectMock.mockRejectedValue(new Error("500 Server Error"));
    renderDialog();

    // The load-error notice shows and Save stays disabled.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-load-error")).toBeInTheDocument(),
    );
    expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(true);

    // Even if a submit is forced, onSubmit bails — no clearing PATCH is sent.
    fireEvent.submit(document.getElementById("project-settings-defaults-form")!);
    expect(updateMock).not.toHaveBeenCalled();
  });

  it("shows no tooltip on a healthy picker that no shortcut opens", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    fireEvent.focus(await screen.findByTestId("new-chat-landing-agent-select"));
    // Give a tooltip time to open, then check none did.
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(screen.queryByTestId("new-chat-landing-agent-tooltip")).toBeNull();
    expect(screen.queryByText("Open model picker")).toBeNull();
  });

  it("offers the same agent set as the composer picker (hidden agents excluded)", async () => {
    // Filter parity with the new-session composer (selectableSessionAgents):
    // if this picker offered an agent the composer hides, a project could pin
    // a default the composer then can't show — the silent-substitution setup.
    availableAgentsMock.mockReturnValue({
      data: [
        pickerAgent(),
        pickerAgent({ id: "ag_nessie", name: "nessie", display_name: "Nessie" }),
      ],
    });
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    // Open the agent picker dropdown (Radix opens on pointerdown), then the
    // custom-agent "Other..." submenu where composed agents are listed.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    expect(screen.getByTestId("new-chat-landing-agent-ag_1")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-agent-ag_nessie")).not.toBeInTheDocument();
    // And the stored default agent is pinned into discovery, so a
    // session-scoped default that the bounded scan misses still resolves here.
    expect(
      availableAgentsMock.mock.calls.some(
        ([opts]) => (opts as { pinnedAgentIds?: string[] } | undefined)?.pinnedAgentIds != null,
      ),
    ).toBe(true);
  });

  // A model default belongs only to a native harness that takes a model
  // override (Claude Code / Codex). These pin the control's visibility, its
  // round-trip through save, and the data-safety edges around it.
  const claudeAgent = () =>
    pickerAgent({
      id: "ag_claude",
      name: "claude-native-ui",
      display_name: "Claude Code",
      harness: "claude-native",
    });

  it("offers a model default only when the default agent has a model choice", async () => {
    availableAgentsMock.mockReturnValue({ data: [pickerAgent(), claudeAgent()] });
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-model")).toBeInTheDocument());

    // Switch the default to a plain bundle agent (under "Other...") → the
    // model field goes away.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_1"));
    await waitFor(() =>
      expect(screen.queryByTestId("project-settings-model")).not.toBeInTheDocument(),
    );
  });

  it("round-trips a stored model default on save", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    const catalogRows = [catalogRow("h1", "claude-native", [{ id: "opus", displayName: "Opus" }])];
    listCatalogsMock.mockResolvedValue(catalogRows);
    syncCatalogsMock.mockResolvedValue(catalogRows);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "opus" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-model")).toBeInTheDocument());
    // The stored model is in the hosts' offer and seeds the control.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent("Opus"),
    );

    // Save untouched — the model rides back out unchanged.
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", { agent_id: "ag_claude", model: "opus" }),
    );
  });

  it("drops a stale model default when the agent has no model choice", async () => {
    // A model stored while Claude Code was the default must not linger as an
    // invisible key after the default agent changes to one without a model
    // override (nothing would consume it, and the field can't clear it).
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_1", model: "opus" },
    });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    expect(screen.queryByTestId("project-settings-model")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith("p_1", { agent_id: "ag_1" }));
  });

  it("preserves a stored model when the default agent hasn't resolved from discovery", async () => {
    // While agent discovery is loading/failing, the stored agent's model
    // capability is unknowable — an unrelated save in that window must not
    // silently delete a valid stored default.
    availableAgentsMock.mockReturnValue({ data: [] });
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "opus", effort: "high" },
    });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        agent_id: "ag_claude",
        model: "opus",
        effort: "high",
      }),
    );
  });

  // The All hosts model field lists from the cached per-host catalogs (the
  // same rows the server's create-time offered check reads), refreshed by one
  // full sync each time the dialog opens.
  it("syncs all catalogs on open and lists the model offer from the synced rows", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude" },
    });
    // The cached list is older (opus only); the sync widens the offer. The
    // list resolves after the sync and must not overwrite its rows.
    let resolveList!: (rows: unknown[]) => void;
    listCatalogsMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveList = resolve;
        }),
    );
    syncCatalogsMock.mockResolvedValue([
      catalogRow("h1", "claude-native", [
        { id: "opus", displayName: "Opus" },
        { id: "sonnet", displayName: "Sonnet" },
      ]),
      catalogRow("h2", "claude-native", [
        { id: "opus", displayName: "Opus" },
        { id: "sonnet", displayName: "Sonnet" },
      ]),
    ]);
    renderDialog();
    await waitFor(() => expect(syncCatalogsMock).toHaveBeenCalledTimes(1));
    expect(syncCatalogsMock).toHaveBeenCalledWith(undefined);

    // The synced rows are applied once the field's hint leaves the empty /
    // refreshing states.
    await waitFor(() => expect(screen.getByTestId("project-settings-model")).toBeEnabled());
    resolveList([catalogRow("h1", "claude-native", [{ id: "opus", displayName: "Opus" }])]);

    fireEvent.click(screen.getByTestId("project-settings-model"));
    await waitFor(() =>
      expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
        "No default",
        "Opus",
        "Sonnet",
      ]),
    );
  });

  it("offers only the models every host's catalog lists, skipping errored rows", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude" },
    });
    const catalogRows = [
      catalogRow("h1", "claude-native", [
        { id: "opus", displayName: "Opus" },
        { id: "sonnet", displayName: "Sonnet" },
      ]),
      catalogRow("h2", "claude-native", [{ id: "opus", displayName: "Opus" }]),
      // An errored row is stale: it neither narrows nor widens the offer.
      {
        ...catalogRow("h3", "claude-native", [{ id: "haiku" }]),
        stale: true,
        error: "unsupported",
      },
    ];
    listCatalogsMock.mockResolvedValue(catalogRows);
    syncCatalogsMock.mockResolvedValue(catalogRows);
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-model")).toBeEnabled());

    fireEvent.click(screen.getByTestId("project-settings-model"));
    await waitFor(() =>
      expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
        "No default",
        "Opus",
      ]),
    );
  });

  it("does not re-sync when the dialog reopens inside the freshness window", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    const { rerenderOpen } = renderDialog();
    await waitFor(() => expect(syncCatalogsMock).toHaveBeenCalledTimes(1));
    // Let the resolved sync land in the shared query cache before reopening.
    await act(async () => {});

    rerenderOpen(false);
    rerenderOpen(true);
    // The reopen re-lists the cached rows but skips the still-fresh sync.
    await waitFor(() => expect(listCatalogsMock).toHaveBeenCalledTimes(2));
    expect(syncCatalogsMock).toHaveBeenCalledTimes(1);
  });

  it("marks a stored model the offer lacks as not offered by every host", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    const catalogRows = [
      catalogRow("h1", "claude-native", [{ id: "sonnet", displayName: "Sonnet" }]),
    ];
    listCatalogsMock.mockResolvedValue(catalogRows);
    syncCatalogsMock.mockResolvedValue(catalogRows);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "opus" },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent("not offered"),
    );
    expect(screen.getByTestId("project-settings-model")).toHaveTextContent(
      "opus (not offered by every host)",
    );

    // The stored value stays selectable so an unrelated save can't drop it.
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", { agent_id: "ag_claude", model: "opus" }),
    );
  });

  it("does not flag a stored model when no host has a catalog for the harness", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    listCatalogsMock.mockResolvedValue([]);
    syncCatalogsMock.mockResolvedValue([]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "opus" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-model")).toBeEnabled());
    expect(screen.getByTestId("project-settings-model")).toHaveTextContent("opus");
    expect(screen.getByTestId("project-settings-model")).not.toHaveTextContent("not offered");
  });

  it("does not flag a stored model every host accepts by its wire model", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    const catalogRows = [
      catalogRow("h1", "claude-native", [
        { id: "opus", model: "claude-opus-5-5", displayName: "Opus" },
      ]),
    ];
    listCatalogsMock.mockResolvedValue(catalogRows);
    syncCatalogsMock.mockResolvedValue(catalogRows);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "claude-opus-5-5" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-model")).toBeEnabled());
    expect(screen.getByTestId("project-settings-model")).toHaveTextContent("claude-opus-5-5");
    expect(screen.getByTestId("project-settings-model")).not.toHaveTextContent("not offered");
  });

  it("drops a list answer from an earlier opening after a reopen", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude" },
    });
    const current = [catalogRow("h1", "claude-native", [{ id: "opus", displayName: "Opus" }])];
    let resolveFirstList!: (rows: unknown[]) => void;
    listCatalogsMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFirstList = resolve;
        }),
    );
    listCatalogsMock.mockResolvedValue(current);
    syncCatalogsMock.mockResolvedValue(current);
    const { rerenderOpen } = renderDialog();
    await waitFor(() => expect(syncCatalogsMock).toHaveBeenCalledTimes(1));
    await act(async () => {});

    rerenderOpen(false);
    rerenderOpen(true);
    await waitFor(() => expect(listCatalogsMock).toHaveBeenCalledTimes(2));
    // The first opening's list answers last, with rows older than the sync's.
    await act(async () => {
      resolveFirstList([
        catalogRow("h1", "claude-native", [{ id: "opus[1m]", displayName: "Opus (1M context)" }]),
      ]);
    });

    await waitFor(() => expect(screen.getByTestId("project-settings-model")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("project-settings-model"));
    await waitFor(() =>
      expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
        "No default",
        "Opus",
      ]),
    );
  });

  it("drops a listed catalog the full sync no longer returns", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude" },
    });
    const laptop = catalogRow("h1", "claude-native", [
      { id: "opus", displayName: "Opus" },
      { id: "sonnet", displayName: "Sonnet" },
    ]);
    // h2 was removed after the cached list was read; the sync omits it.
    listCatalogsMock.mockResolvedValue([
      laptop,
      catalogRow("h2", "claude-native", [{ id: "opus", displayName: "Opus" }]),
    ]);
    let resolveFullSync!: (rows: unknown[]) => void;
    syncCatalogsMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFullSync = resolve;
        }),
    );
    renderDialog();
    await waitFor(() => expect(listCatalogsMock).toHaveBeenCalledTimes(1));
    // Let the list land first, so the stale h2 row is in state when the sync answers.
    await act(async () => {});
    await act(async () => {
      resolveFullSync([laptop]);
    });
    await waitFor(() => expect(screen.queryByText("Refreshing models…")).not.toBeInTheDocument());

    fireEvent.click(screen.getByTestId("project-settings-model"));
    await waitFor(() =>
      expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
        "No default",
        "Opus",
        "Sonnet",
      ]),
    );
  });

  it("keeps a per-host catalog synced while the open-time sync was running", async () => {
    hostsMock.mockReturnValue({
      data: [{ ...LAPTOP, configured_harnesses: { "claude-native": true } }],
    });
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    let resolveFullSync!: (rows: unknown[]) => void;
    syncCatalogsMock.mockImplementation((options?: { hostId?: string }) =>
      options?.hostId
        ? Promise.resolve([
            catalogRow("h1", "claude-native", [{ id: "opus", displayName: "Opus" }]),
          ])
        : new Promise((resolve) => {
            resolveFullSync = resolve;
          }),
    );
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    fireEvent.click(screen.getByTestId("project-settings-add-host"));
    fireEvent.click(await screen.findByRole("option", { name: "Laptop" }));
    await pickOption("project-settings-host-agent-h1", "Claude Code");
    await pickOption("project-settings-host-model-h1", "Opus");

    // The full sync answers last and its snapshot lacks the pair.
    await act(async () => {
      resolveFullSync([]);
    });
    fireEvent.click(screen.getByTestId("project-settings-host-model-h1"));
    expect(await screen.findByRole("option", { name: "Opus" })).toBeInTheDocument();
  });

  it("hints Refreshing models… while the open-time sync is in flight", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude" },
    });
    listCatalogsMock.mockResolvedValue([
      catalogRow("h1", "claude-native", [{ id: "opus", displayName: "Opus" }]),
    ]);
    let resolveSync!: (rows: unknown[]) => void;
    syncCatalogsMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSync = resolve;
        }),
    );
    renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "About model" }));
    expect(await screen.findByText("Refreshing models…")).toBeInTheDocument();

    resolveSync([
      catalogRow("h1", "claude-native", [
        { id: "opus", displayName: "Opus" },
        { id: "sonnet", displayName: "Sonnet" },
      ]),
    ]);
    await waitFor(() => expect(screen.queryByText("Refreshing models…")).not.toBeInTheDocument());
    fireEvent.click(screen.getByTestId("project-settings-model"));
    await waitFor(() =>
      expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
        "No default",
        "Opus",
        "Sonnet",
      ]),
    );
  });

  it("shows both tabs and mounts the Code section without the feature flag", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    expect(screen.getByRole("tab", { name: "Session defaults" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Code" })).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Code" }), { button: 0 });
    expect(await screen.findByTestId("project-code-section")).toHaveAttribute(
      "data-project-id",
      "p_1",
    );
    expect(screen.getByTestId("project-settings-save")).toBeInTheDocument();
  });

  it("hints the code repository's default branch for the base branch", async () => {
    getCollaborationMock.mockResolvedValue({
      repositories: [
        {
          id: "r_1",
          project_id: "p_1",
          name: "web",
          role: "code",
          remote_url: "https://example.test/team/web.git",
          default_branch: "release",
          context_manifest_path: "",
          revision: 1,
          created_at: 1,
          updated_at: null,
        },
      ],
      bindings: [],
      problems: [],
    });
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Code" }), { button: 0 });
    fireEvent.click(screen.getByRole("button", { name: "About base branch" }));
    expect(await screen.findByText(/default branch \(release\)/)).toBeInTheDocument();
  });

  it.each(["pointer", "keyboard"] as const)(
    "keeps the selected tab and visible panel aligned when switching to Code by %s",
    async (input) => {
      getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
      renderDialog();
      await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());

      const defaultsTab = screen.getByRole("tab", { name: "Session defaults" });
      const codeTab = screen.getByRole("tab", { name: "Code" });
      const defaultsPanel = document.getElementById(defaultsTab.getAttribute("aria-controls")!)!;
      const codePanel = document.getElementById(codeTab.getAttribute("aria-controls")!)!;
      expect(defaultsTab).toHaveAttribute("aria-selected", "true");
      expect(codeTab).toHaveAttribute("aria-selected", "false");
      expect(defaultsPanel).toBeVisible();
      expect(codePanel).not.toBeVisible();

      if (input === "pointer") {
        fireEvent.mouseDown(codeTab, { button: 0, ctrlKey: false });
      } else {
        act(() => defaultsTab.focus());
        fireEvent.keyDown(defaultsTab, { key: "ArrowRight" });
        await waitFor(() => expect(codeTab).toHaveFocus());
      }
      expect(codeTab).toHaveAttribute("aria-selected", "true");
      expect(defaultsTab).toHaveAttribute("aria-selected", "false");
      expect(codeTab).toHaveAttribute("data-state", "active");
      expect(defaultsTab).toHaveAttribute("data-state", "inactive");
      expect(codePanel).toBeVisible();
      expect(defaultsPanel).not.toBeVisible();
    },
  );

  it("connects each tab to its labelled panel", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    const tabs = screen.getAllByRole("tab");
    expect(tabs).toHaveLength(2);
    for (const tab of tabs) {
      const panel = document.getElementById(tab.getAttribute("aria-controls")!);
      expect(panel).toHaveAttribute("role", "tabpanel");
      expect(panel).toHaveAttribute("aria-labelledby", tab.id);
      expect(panel).toHaveAttribute("tabindex", "0");
    }
  });

  it("shows tab-specific actions and preserves the defaults draft", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    const { rerenderOpen } = renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Code" }), { button: 0 });
    await waitFor(() => expect(screen.getByTestId("project-code-section")).toBeInTheDocument());
    expect(screen.getByTestId("project-settings-save")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Session defaults" }), { button: 0 });
    expect(screen.getByTestId("project-settings-save")).toBeInTheDocument();
    expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
      "data-state",
      "checked",
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Code" }), { button: 0 });
    rerenderOpen(false);
    rerenderOpen(true);
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Session defaults" })).toHaveAttribute(
        "aria-selected",
        "true",
      ),
    );
    expect(screen.getByTestId("project-settings-save")).toBeInTheDocument();
  });

  it("keeps an edited default when a Code folder change refetches entries", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    listEntriesMock.mockResolvedValue([entry("h1", "/old")]);
    const { client } = renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    // An unsaved Session-defaults edit.
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
      "data-state",
      "checked",
    );

    // A folder change in the Code tab refetches the entries with new data.
    listEntriesMock.mockResolvedValue([entry("h1", "/new")]);
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["project-entries", "p_1"] });
    });
    await waitFor(() => expect(listEntriesMock).toHaveBeenCalledTimes(2));

    // The refetch must not reset the edit from the stored config.
    expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
      "data-state",
      "checked",
    );
  });

  // The per-host defaults editor: a list row per host with its directory and
  // a summary chip, the selected row's detail on the right, and the stored
  // `config.calling_defaults` round-tripped by Save.
  const codexSdkAgent = () =>
    pickerAgent({
      id: "ag_codex_sdk",
      name: "codex-sdk",
      display_name: "Codex SDK",
      harness: "codex",
    });

  it("renders the host list chip and round-trips the stored per-host set", async () => {
    hostsMock.mockReturnValue({ data: [LAPTOP, DESKTOP] });
    availableAgentsMock.mockReturnValue({ data: [claudeAgent(), codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/repo/one")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: { codex: { model: "gpt-6-sol", effort: "high" } },
          },
        },
      },
    });
    const catalogRows = [
      catalogRow("h1", "codex", [{ id: "gpt-6-sol", displayName: "GPT-6-Sol" }]),
    ];
    listCatalogsMock.mockResolvedValue(catalogRows);
    // The dialog's open-time full sync replaces the listed rows, so it must
    // return them too.
    syncCatalogsMock.mockResolvedValue(catalogRows);
    renderDialog();

    await waitFor(() =>
      expect(screen.getByTestId("project-settings-host-summary-h1")).toHaveTextContent(
        "Codex SDK · GPT-6-Sol · High",
      ),
    );
    // The first row is selected, so its detail shows the set.
    expect(screen.getByTestId("project-settings-host-model-h1")).toHaveTextContent("GPT-6-Sol");
    expect(screen.getByTestId("project-settings-host-effort-h1")).toHaveTextContent("High");

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: { codex: { model: "gpt-6-sol", effort: "high" } },
          },
        },
      }),
    );
  });

  it("adds a host and edits its agent / model / effort (one sync per pair)", async () => {
    hostsMock.mockReturnValue({
      data: [{ ...LAPTOP, configured_harnesses: { "claude-native": true, "codex-native": false } }],
    });
    availableAgentsMock.mockReturnValue({
      data: [
        claudeAgent(),
        pickerAgent({
          id: "ag_codex",
          name: "codex-native-ui",
          display_name: "Codex",
          harness: "codex-native",
        }),
      ],
    });
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    // The open-time full sync (no filter) returns nothing; only the per-pair
    // sync below fills (h1, claude-native).
    syncCatalogsMock.mockImplementation(async (options?: { hostId?: string }) =>
      options?.hostId
        ? [catalogRow("h1", "claude-native", [{ id: "opus", displayName: "Opus" }])]
        : [],
    );
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-add-host"));
    fireEvent.click(await screen.findByRole("option", { name: "Laptop" }));

    // Only agents usable on this host are offered: Claude Code is ready, the
    // host-reported-unready Codex is not.
    fireEvent.click(screen.getByTestId("project-settings-host-agent-h1"));
    expect(await screen.findByRole("option", { name: "Claude Code" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Codex" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Claude Code" }));

    // Opening the model dropdown syncs the missing (h1, claude-native) pair
    // once; the now-cached pair is not re-synced by the sibling dropdown.
    // The open-time full sync also calls the mock, so count the filtered
    // (per-pair) calls specifically.
    const pairSyncs = () =>
      syncCatalogsMock.mock.calls.filter(([options]) => options !== undefined);
    await pickOption("project-settings-host-model-h1", "Opus");
    expect(pairSyncs()).toHaveLength(1);
    expect(syncCatalogsMock).toHaveBeenCalledWith({ hostId: "h1", harness: "claude-native" });
    fireEvent.click(screen.getByTestId("project-settings-host-effort-h1-high"));
    expect(pairSyncs()).toHaveLength(1);

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: {
          h1: {
            agent_id: "ag_claude",
            harnesses: { "claude-native": { model: "opus", effort: "high" } },
          },
        },
      }),
    );
  });

  it("saves speed and permission in the selected and other harness rows", async () => {
    const codexRows = [
      catalogRow("h1", "codex", [
        { id: "gpt-a", isDefault: true, serviceTiers: [{ id: "priority", name: "Fast" }] },
      ]),
    ];
    listCatalogsMock.mockResolvedValue(codexRows);
    syncCatalogsMock.mockResolvedValue(codexRows);
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/project")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: {
              codex: { speed: "standard", permission: "read-only" },
              "claude-native": { speed: "standard", permission: "plan" },
              "claude-sdk": { speed: "fast" },
            },
          },
        },
      },
    });
    renderDialog();
    expect(await screen.findByTestId("project-settings-host-speed-h1")).toHaveTextContent(
      "Standard",
    );
    expect(screen.getByTestId("project-settings-host-permission-h1")).toHaveTextContent(
      "Read Only",
    );
    await pickOption("project-settings-host-speed-h1", "Fast");
    await pickOption("project-settings-host-permission-h1", "Approve for me");
    expect(screen.queryByTestId("project-settings-host-other-toggle-h1")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: {
              codex: { speed: "fast", permission: "approve-for-me" },
            },
          },
        },
      }),
    );
  });

  it("clears model and effort with Default without storing a clear word", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/repo")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: {
              codex: {
                model: "gpt-6-sol",
                effort: "high",
                speed: "fast",
                permission: "approve-for-me",
              },
            },
          },
        },
      },
    });
    const catalogRows = [
      catalogRow("h1", "codex", [
        {
          id: "gpt-6-sol",
          displayName: "GPT-6-Sol",
          serviceTiers: [{ id: "priority", name: "Fast" }],
        },
      ]),
    ];
    listCatalogsMock.mockResolvedValue(catalogRows);
    // The dialog's open-time full sync replaces the listed rows, so it must
    // return them too.
    syncCatalogsMock.mockResolvedValue(catalogRows);
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-host-summary-h1")).toHaveTextContent(
        "Codex SDK · GPT-6-Sol · High",
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Reset Effort" }));
    for (const field of ["model", "speed", "permission"]) {
      fireEvent.click(screen.getByTestId(`project-settings-host-reset-${field}-h1`));
    }
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: { h1: { agent_id: "ag_codex_sdk" } },
      }),
    );
  });

  // Inside the dialog's <form>, Radix mirrors each Select into a hidden native
  // <select>; a value it has no option for yet must not come back as a pick.
  it("keeps a host's stored agent and model when its row is selected", async () => {
    hostsMock.mockReturnValue({
      data: [{ ...LAPTOP, configured_harnesses: { "claude-native": false } }, DESKTOP],
    });
    availableAgentsMock.mockReturnValue({ data: [claudeAgent(), codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/repo/one"), entry("h2", "/repo/two")]);
    const callingDefaults = {
      h1: {
        agent_id: "ag_codex_sdk",
        harnesses: { codex: { model: "gpt-6-sol", effort: "high" } },
      },
      h2: {
        agent_id: "ag_claude",
        harnesses: { "claude-native": { model: "opus", effort: "xhigh" } },
      },
    };
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { calling_defaults: callingDefaults },
    });
    const catalogRows = [
      catalogRow("h1", "codex", [{ id: "gpt-6-sol", displayName: "GPT-6-Sol" }]),
      catalogRow("h2", "claude-native", [{ id: "opus", displayName: "Opus" }]),
    ];
    listCatalogsMock.mockResolvedValue(catalogRows);
    syncCatalogsMock.mockResolvedValue(catalogRows);
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-host-summary-h2")).toHaveTextContent(
        "Claude Code · Opus · xHigh",
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-entry-h2"));
    await screen.findByTestId("project-settings-host-detail-h2");

    expect(screen.getByTestId("project-settings-host-summary-h2")).toHaveTextContent(
      "Claude Code · Opus · xHigh",
    );
    expect(screen.getByTestId("project-settings-host-agent-h2")).toHaveTextContent("Claude Code");
    expect(screen.getByTestId("project-settings-host-model-h2")).toHaveTextContent("Opus");
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", { calling_defaults: callingDefaults }),
    );
  });

  it("shows the new harness's stored model when a host row's agent changes", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent(), codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/repo/one")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: {
              codex: { model: "gpt-6-sol", effort: "high" },
              "claude-native": { model: "opus" },
            },
          },
        },
      },
    });
    const catalogRows = [
      catalogRow("h1", "codex", [{ id: "gpt-6-sol", displayName: "GPT-6-Sol" }]),
      catalogRow("h1", "claude-native", [{ id: "opus", displayName: "Opus" }]),
    ];
    listCatalogsMock.mockResolvedValue(catalogRows);
    syncCatalogsMock.mockResolvedValue(catalogRows);
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-host-model-h1")).toHaveTextContent("GPT-6-Sol"),
    );

    await pickOption("project-settings-host-agent-h1", "Claude Code");

    expect(screen.getByTestId("project-settings-host-model-h1")).toHaveTextContent("Opus");
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: {
          h1: {
            agent_id: "ag_claude",
            harnesses: {
              "claude-native": { model: "opus" },
            },
          },
        },
      }),
    );
  });

  it("removes a host row's calling_defaults without touching its project folder", async () => {
    hostsMock.mockReturnValue({ data: [LAPTOP, DESKTOP] });
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/repo/one"), entry("h2", "/repo/two")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: {
          h1: { agent_id: "ag_claude" },
          h2: { agent_id: "ag_claude", harnesses: { "claude-native": { model: "opus" } } },
        },
      },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-entry-h2")).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByTestId("project-settings-entry-remove-h2"));
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: { h1: { agent_id: "ag_claude" } },
      }),
    );
    // Removing a host drops both its entry and its defaults.
    expect(deleteEntryMock).toHaveBeenCalledWith("p_1", "h2");
    expect(putEntryMock).not.toHaveBeenCalled();
  });

  it("hides model and effort for a joint agent and says Set by members", async () => {
    availableAgentsMock.mockReturnValue({
      data: [
        pickerAgent({
          id: "ca_joint",
          name: "my-joint",
          display_name: "My Joint",
          harness: "codex",
        }),
      ],
    });
    listEntriesMock.mockResolvedValue([entry("h1", "/repo")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { calling_defaults: { h1: { agent_id: "ca_joint" } } },
    });
    renderDialog();

    await waitFor(() =>
      expect(screen.getByTestId("project-settings-host-members-h1")).toHaveTextContent(
        "Set by members",
      ),
    );
    expect(screen.getByTestId("project-settings-host-summary-h1")).toHaveTextContent(
      "My Joint · Set by members",
    );
    expect(screen.queryByTestId("project-settings-host-model-h1")).not.toBeInTheDocument();
    expect(screen.queryByTestId("project-settings-host-effort-h1")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: { h1: { agent_id: "ca_joint" } },
      }),
    );
  });

  it("moves the legacy agent / model into the All hosts row and round-trips them", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    const catalogRows = [catalogRow("h1", "claude-native", [{ id: "opus", displayName: "Opus" }])];
    listCatalogsMock.mockResolvedValue(catalogRows);
    syncCatalogsMock.mockResolvedValue(catalogRows);
    listEntriesMock.mockResolvedValue([entry("h1", "/repo")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "opus" },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-entry-h1")).toBeInTheDocument(),
    );
    // The host detail is selected, not the legacy fallback.
    expect(screen.queryByTestId("project-settings-agent")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("project-settings-all-hosts"));
    expect(screen.getByTestId("project-settings-agent")).toBeInTheDocument();
    expect(screen.getByTestId("project-settings-model")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", { agent_id: "ag_claude", model: "opus" }),
    );
  });

  it("truncates a 200-character directory with the full path in the title", async () => {
    const longPath = `/${"a".repeat(199)}`;
    listEntriesMock.mockResolvedValue([entry("h1", longPath)]);
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();

    const pathEl = await screen.findByTestId("project-settings-host-path-h1");
    expect(pathEl).toHaveTextContent(longPath);
    expect(pathEl).toHaveAttribute("title", longPath);
    expect(pathEl.className).toContain("truncate");
  });

  it("opens one host detail at a time in the accordion below md", async () => {
    const restoreViewport = useMobileViewport();
    try {
      hostsMock.mockReturnValue({ data: [LAPTOP, DESKTOP] });
      listEntriesMock.mockResolvedValue([entry("h1", "/one"), entry("h2", "/two")]);
      getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
      renderDialog();

      // The first row starts expanded; the second stays collapsed.
      expect(await screen.findByTestId("project-settings-host-detail-h1")).toBeInTheDocument();
      expect(screen.queryByTestId("project-settings-host-detail-h2")).not.toBeInTheDocument();

      fireEvent.click(screen.getByTestId("project-settings-entry-h2"));
      expect(screen.getByTestId("project-settings-host-detail-h2")).toBeInTheDocument();
      expect(screen.queryByTestId("project-settings-host-detail-h1")).not.toBeInTheDocument();

      // Tapping the open row collapses it.
      fireEvent.click(screen.getByTestId("project-settings-entry-h2"));
      expect(screen.queryByTestId("project-settings-host-detail-h2")).not.toBeInTheDocument();
    } finally {
      restoreViewport();
    }
  });

  it("leads a project without an entry to its selected host's folder", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h1" } });
    renderDialog();
    const detail = await screen.findByTestId("project-settings-host-detail-h1");
    expect(detail.firstElementChild).toHaveTextContent("Entry folder");
    expect(screen.getByTestId("project-settings-entry-browse-h1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "About entry folder" }));
    expect(screen.getByText(/Each host has its own path/)).toBeInTheDocument();
  });

  it("offers a host before creating a label-only project's entry", async () => {
    renderDialog(null);
    expect(screen.getByTestId("project-settings-directories-empty")).toHaveTextContent(
      "Select a host to set its entry folder",
    );
  });

  it("shows a missing entry in a real project row", async () => {
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { calling_defaults: { h1: { agent_id: "ag_1" } } },
    });
    renderDialog();

    await screen.findByTestId("project-settings-entry-h1");
    expect(screen.getByTestId("project-settings-host-path-h1")).toHaveTextContent("No directory");
  });

  it("explains the all-hosts fallback in plain words", async () => {
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();

    await screen.findByTestId("project-settings-all-hosts");
    fireEvent.click(screen.getByTestId("project-settings-all-hosts"));
    fireEvent.click(screen.getByRole("button", { name: "About all-host defaults" }));
    expect(screen.getByText("Used for hosts without their own defaults.")).toBeInTheDocument();
  });

  it("shows the concrete inherited value and resets only the selected harness", async () => {
    window.localStorage.setItem(
      "omnigent:calling-defaults",
      JSON.stringify({ h1: { codex: { model: "master-model", effort: "medium" } } }),
    );
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: {
              codex: { model: "local-model", effort: "high" },
              "claude-native": { model: "sonnet" },
            },
          },
        },
      },
    });
    renderDialog();
    await screen.findByTestId("project-settings-host-model-h1");
    fireEvent.click(screen.getByTestId("project-settings-host-reset-model-h1"));
    expect(screen.getByTestId("project-settings-host-model-h1")).toHaveTextContent("master-model");
    fireEvent.click(screen.getByTestId("project-settings-host-reset-row-h1-codex"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: {
          h1: { agent_id: "ag_codex_sdk" },
        },
      }),
    );
  });

  it("keeps a switched agent's harness row and discards unsaved edits on Cancel", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent(), claudeAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: { codex: { model: "gpt-6-sol" }, "claude-native": { model: "sonnet" } },
          },
        },
      },
    });
    const dialog = renderDialog();
    await screen.findByTestId("project-settings-host-agent-h1");
    await pickOption("project-settings-host-agent-h1", "Claude Code");
    expect(screen.getByTestId("project-settings-host-model-h1")).toHaveTextContent("sonnet");
    expect(await openHarnessAction("project-settings-host-copy-h1-claude-native")).toHaveAttribute(
      "data-disabled",
    );
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(dialog.onOpenChange).toHaveBeenCalledWith(false);
    expect(updateMock).not.toHaveBeenCalled();
    dialog.rerenderOpen(false);
    dialog.rerenderOpen(true);
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-host-model-h1")).toHaveTextContent("gpt-6-sol"),
    );
  });

  it("copies saved selected fields to applicable targets without sending folders or Agent", async () => {
    const source = {
      id: "p_1",
      name: "Work",
      config_revision: "source-revision",
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: { codex: { model: "gpt-6-sol", permission: "read-only" } },
          },
        },
      },
    };
    const target = { id: "p_2", name: "Other", config_revision: "target-revision", config: {} };
    const missing = {
      id: "p_3",
      name: "No folder",
      config_revision: "missing-revision",
      config: {},
    };
    getProjectMock.mockImplementation(async (id) =>
      id === "p_1" ? source : id === "p_2" ? target : missing,
    );
    listProjectsMock.mockResolvedValue([source, target, missing]);
    listEntriesMock.mockImplementation(async (id) =>
      id === "p_3" ? [] : [entry("h1", `/opt/work/${id}`)],
    );
    hostsMock.mockReturnValue({ data: [{ ...LAPTOP, configured_harnesses: { codex: true } }] });
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    const catalog = [catalogRow("h1", "codex", [{ id: "gpt-6-sol" }])];
    listCatalogsMock.mockResolvedValue(catalog);
    syncCatalogsMock.mockResolvedValue(catalog);
    patchDefaultsMock.mockResolvedValue({ ...target, config: { calling_defaults: {} } });
    renderDialog();
    const copy = await openHarnessAction("project-settings-host-copy-h1-codex");
    await waitFor(() => expect(copy).not.toHaveAttribute("data-disabled"));
    fireEvent.click(copy);
    expect(await screen.findByTestId("project-settings-copy-panel")).toBeInTheDocument();
    expect(screen.getByTestId("project-settings-copy-summary")).toHaveTextContent(
      "All 1 applicable projects · 1 skipped",
    );
    fireEvent.click(screen.getByRole("button", { name: "Change…" }));
    expect(screen.getByRole("dialog", { name: "Apply to which projects" })).toHaveTextContent(
      "Other",
    );
    fireEvent.click(screen.getByRole("button", { name: "Use selected projects" }));
    expect(screen.queryByTestId("project-settings-copy-field-agent")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Apply selected fields" }));
    await waitFor(() => expect(patchDefaultsMock).toHaveBeenCalledTimes(1));
    expect(patchDefaultsMock).toHaveBeenCalledWith("p_2", {
      expected_revision: "target-revision",
      host_id: "h1",
      harness: "codex",
      fields: { model: "gpt-6-sol", effort: null, speed: null, permission: "read-only" },
      copy_agent: true,
      agent_id: "ag_codex_sdk",
    });
    expect(patchDefaultsMock).toHaveBeenCalledTimes(1);
  });

  it("updates the master four fields while retaining project overrides", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config_revision: "saved-revision",
      config: {
        calling_defaults: {
          h1: { agent_id: "ag_codex_sdk", harnesses: { codex: { model: "gpt-6-sol" } } },
        },
      },
    });
    renderDialog();
    const master = await openHarnessAction("project-settings-host-master-h1-codex");
    await waitFor(() => expect(master).not.toHaveAttribute("data-disabled"));
    fireEvent.click(master);
    expect(screen.getByTestId("project-settings-master-panel")).toHaveTextContent(
      "Model: gpt-6-sol",
    );
    expect(screen.getByTestId("project-settings-master-panel")).toHaveTextContent(
      "Applies on Laptop to every project on this host; projects with their own changes keep them, and the default agent is not changed.",
    );
    expect(readCallingDefaults()).toEqual({});
    fireEvent.click(screen.getByRole("button", { name: "Save host defaults" }));
    await waitFor(() => expect(readCallingDefaults().h1.codex.model).toBe("gpt-6-sol"));
    expect(updateMock).not.toHaveBeenCalled();
  });

  it.each([
    ["model", "Shared model"],
    ["speed", "Standard"],
    ["permission", "Read Only"],
  ])("keeps inherited and explicit same-value %s selections distinct", async (field, label) => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: { h1: { agent_id: "ag_codex_sdk" } },
      },
    });
    localStorage.setItem(
      "omnigent:calling-defaults",
      JSON.stringify({
        h1: {
          codex: {
            model: "shared-model",
            effort: "xhigh",
            speed: "standard",
            permission: "read-only",
          },
        },
      }),
    );
    const rows = [
      catalogRow("h1", "codex", [
        {
          id: "shared-model",
          displayName: "Shared model",
          supportedReasoningEfforts: [{ reasoningEffort: "xhigh" }],
        },
      ]),
    ];
    listCatalogsMock.mockResolvedValue(rows);
    syncCatalogsMock.mockResolvedValue(rows);
    renderDialog();
    const trigger = await screen.findByTestId(`project-settings-host-${field}-h1`);
    await waitFor(() => expect(trigger).toHaveTextContent(label));
    const reset = screen.getByTestId(`project-settings-host-reset-${field}-h1`);
    expect(reset).toBeDisabled();
    fireEvent.click(trigger);
    expect(await screen.findByRole("option", { name: "Default" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    const explicitOption = screen.getByRole("option", { name: label });
    expect(explicitOption).toHaveAttribute("aria-selected", "false");
    fireEvent.click(explicitOption);
    expect(trigger).toHaveTextContent(label);
    expect(reset).toBeEnabled();
    fireEvent.click(trigger);
    expect(await screen.findByRole("option", { name: label })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    fireEvent.click(screen.getByRole("option", { name: "Default" }));
    expect(trigger).toHaveTextContent(label);
    expect(reset).toBeDisabled();
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: { h1: { agent_id: "ag_codex_sdk" } },
      }),
    );
  });

  it("keeps inherited and explicit same-value effort selections distinct", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { calling_defaults: { h1: { agent_id: "ag_codex_sdk" } } },
    });
    localStorage.setItem(
      "omnigent:calling-defaults",
      JSON.stringify({ h1: { codex: { model: "shared-model", effort: "xhigh" } } }),
    );
    const rows = [
      catalogRow("h1", "codex", [
        {
          id: "shared-model",
          displayName: "Shared model",
          supportedReasoningEfforts: [{ reasoningEffort: "xhigh" }],
        },
      ]),
    ];
    listCatalogsMock.mockResolvedValue(rows);
    syncCatalogsMock.mockResolvedValue(rows);
    renderDialog();

    const meter = await screen.findByTestId("project-settings-host-effort-h1");
    const explicit = screen.getByTestId("project-settings-host-effort-h1-xhigh");
    expect(meter).toHaveTextContent("Default");
    expect(explicit).toHaveAttribute("aria-checked", "false");
    expect(explicit.firstElementChild).toHaveClass("bg-companion/45");

    fireEvent.click(explicit);
    expect(meter).toHaveTextContent("xHigh");
    fireEvent.click(screen.getByRole("button", { name: "Reset Effort" }));
    expect(meter).toHaveTextContent("Default");
    expect(explicit).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Reset Effort" })).toBeNull();

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: { h1: { agent_id: "ag_codex_sdk" } },
      }),
    );
  });

  it("draws the effective model's default effort while the meter is unset", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: {
          h1: { agent_id: "ag_codex_sdk", harnesses: { codex: { model: "gpt-6-sol" } } },
        },
      },
    });
    const rows = [
      catalogRow("h1", "codex", [
        {
          id: "gpt-6-sol",
          displayName: "GPT-6 Sol",
          isDefault: true,
          defaultReasoningEffort: "high",
          supportedReasoningEfforts: [
            { reasoningEffort: "low" },
            { reasoningEffort: "medium" },
            { reasoningEffort: "high" },
            { reasoningEffort: "xhigh" },
          ],
        },
      ]),
    ];
    listCatalogsMock.mockResolvedValue(rows);
    syncCatalogsMock.mockResolvedValue(rows);
    renderDialog();

    const meter = await screen.findByTestId("project-settings-host-effort-h1");
    expect(meter).toHaveTextContent("Default");
    for (const level of ["low", "medium", "high"]) {
      expect(
        screen.getByTestId(`project-settings-host-effort-h1-${level}`).firstElementChild,
      ).toHaveClass("bg-companion/45");
    }
    expect(
      screen.getByTestId("project-settings-host-effort-h1-xhigh").firstElementChild,
    ).not.toHaveClass("bg-companion/45");

    // The old Reset button's id rides on the meter's reset control.
    expect(screen.queryByTestId("project-settings-host-reset-effort-h1")).toBeNull();
    fireEvent.click(screen.getByTestId("project-settings-host-effort-h1-high"));
    const reset = screen.getByTestId("project-settings-host-reset-effort-h1");
    expect(reset).toHaveTextContent("Reset Effort");
    fireEvent.click(reset);
    expect(meter).toHaveTextContent("Default");
    expect(screen.queryByTestId("project-settings-host-reset-effort-h1")).toBeNull();
  });

  it("shows Default for unresolved fields in the default harness row", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: { h1: { agent_id: "ag_codex_sdk", harnesses: { "claude-native": {} } } },
      },
    });
    renderDialog();
    await screen.findByTestId("project-settings-host-model-h1");
    for (const field of ["model", "effort", "speed", "permission"]) {
      expectPickerLabel(`project-settings-host-${field}-h1`, "Default");
    }
    expect(screen.queryByTestId("project-settings-host-other-toggle-h1")).not.toBeInTheDocument();
  });

  it("shows the All hosts Agent instead of treating another harness row as the default", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent(), claudeAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        agent_id: "ag_claude",
        calling_defaults: { h1: { harnesses: { codex: { model: "gpt-6-sol" } } } },
      },
    });
    renderDialog();
    expect(await screen.findByTestId("project-settings-host-agent-h1")).toHaveTextContent(
      "Use project agent · Claude Code",
    );
    expect(screen.getByTestId("project-settings-entry-h1")).toHaveTextContent(
      "Project agent · Claude Code",
    );
    expect(screen.getByTestId("project-settings-host-more-h1-claude-native")).toBeInTheDocument();
  });

  it.each(["codex", "codex-native"])(
    "uses the inherited %s model for effort and speed after clearing a model override",
    async (harness) => {
      const chosenAgent =
        harness === "codex"
          ? codexSdkAgent()
          : pickerAgent({
              id: "ag_codex",
              name: "codex-native-ui",
              display_name: "Codex",
              harness,
            });
      availableAgentsMock.mockReturnValue({ data: [chosenAgent] });
      const globalModel = harness === "codex-native" ? { model: "project-model" } : {};
      localStorage.setItem(
        "omnigent:calling-defaults",
        JSON.stringify({ h1: { codex: { model: "project-model" } } }),
      );
      listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
      getProjectMock.mockResolvedValue({
        id: "p_1",
        name: "Work",
        config: {
          agent_id: chosenAgent.id,
          ...globalModel,
          calling_defaults: {
            h1: { harnesses: { [harness]: { model: "cli-model", speed: "fast" } } },
          },
        },
      });
      const rows = [
        catalogRow("h1", harness, [
          {
            id: "cli-model",
            isDefault: true,
            serviceTiers: [{ id: "priority", name: "Fast" }],
            supportedReasoningEfforts: [{ reasoningEffort: "low" }],
          },
          { id: "project-model", supportedReasoningEfforts: [{ reasoningEffort: "high" }] },
        ]),
      ];
      listCatalogsMock.mockResolvedValue(rows);
      syncCatalogsMock.mockResolvedValue(rows);
      renderDialog();
      await screen.findByTestId("project-settings-host-reset-model-h1");
      fireEvent.click(screen.getByTestId("project-settings-host-reset-model-h1"));
      expect(screen.getByTestId("project-settings-host-model-h1")).toHaveTextContent(
        "project-model",
      );
      fireEvent.click(screen.getByTestId("project-settings-host-effort-h1-high"));
      fireEvent.click(screen.getByTestId("project-settings-host-speed-h1"));
      expect(screen.queryByRole("option", { name: "Fast" })).not.toBeInTheDocument();
      fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(updateMock).toHaveBeenCalledWith("p_1", {
          agent_id: chosenAgent.id,
          ...globalModel,
          calling_defaults: { h1: { harnesses: { [harness]: { effort: "high" } } } },
        }),
      );
    },
  );

  function openCopyPreview() {
    fireEvent.click(screen.getByRole("button", { name: "Change…" }));
    return screen.getByRole("dialog", { name: "Apply to which projects" });
  }

  function closeCopyPreview() {
    fireEvent.click(screen.getByRole("button", { name: "Use selected projects" }));
  }

  it("previews unavailable fields and reports a target revision conflict", async () => {
    const source = {
      id: "p_1",
      name: "Work",
      config_revision: "source-revision",
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: { codex: { model: "unavailable-model", speed: "fast" } },
          },
        },
      },
    };
    const target = { id: "p_2", name: "Other", config_revision: "target-revision", config: {} };
    getProjectMock.mockImplementation(async (id) => (id === "p_1" ? source : target));
    listProjectsMock.mockResolvedValue([source, target]);
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    hostsMock.mockReturnValue({ data: [{ ...LAPTOP, configured_harnesses: { codex: true } }] });
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    const catalog = [catalogRow("h1", "codex", [{ id: "gpt-6-sol" }])];
    listCatalogsMock.mockResolvedValue(catalog);
    syncCatalogsMock.mockResolvedValue(catalog);
    patchDefaultsMock.mockRejectedValue(new Error("Project settings changed"));
    renderDialog();
    const copy = await openHarnessAction("project-settings-host-copy-h1-codex");
    await waitFor(() => expect(copy).not.toHaveAttribute("data-disabled"));
    fireEvent.click(copy);
    await screen.findByTestId("project-settings-copy-panel");
    expect(openCopyPreview()).toHaveTextContent("model unavailable");
    expect(screen.getByRole("dialog", { name: "Apply to which projects" })).toHaveTextContent(
      "speed unavailable",
    );
    closeCopyPreview();
    fireEvent.click(screen.getByRole("button", { name: "Apply selected fields" }));
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-copy-results")).toHaveTextContent(
        "Other: failed — Project settings changed",
      ),
    );
    expect(patchDefaultsMock).toHaveBeenCalledWith("p_2", {
      expected_revision: "target-revision",
      host_id: "h1",
      harness: "codex",
      fields: { effort: null, permission: null },
      copy_agent: true,
      agent_id: "ag_codex_sdk",
    });
  });

  it("refuses to publish stale source settings as master defaults", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    const saved = {
      id: "p_1",
      name: "Work",
      config_revision: "before",
      config: {
        calling_defaults: {
          h1: { agent_id: "ag_codex_sdk", harnesses: { codex: { model: "gpt-6-sol" } } },
        },
      },
    };
    getProjectMock.mockResolvedValueOnce(saved).mockResolvedValue({
      ...saved,
      config_revision: "after",
      config: {
        calling_defaults: {
          h1: { agent_id: "ag_codex_sdk", harnesses: { codex: { model: "changed" } } },
        },
      },
    });
    renderDialog();
    const master = await openHarnessAction("project-settings-host-master-h1-codex");
    await waitFor(() => expect(master).not.toHaveAttribute("data-disabled"));
    fireEvent.click(master);
    fireEvent.click(screen.getByRole("button", { name: "Save host defaults" }));
    expect(
      await screen.findByText(/The source project changed\. Reopen its settings/),
    ).toBeInTheDocument();
    expect(readCallingDefaults()).toEqual({});
  });

  it("skips targets without a runnable matching harness, even with a saved folder", async () => {
    const source = {
      id: "p_1",
      name: "Work",
      config_revision: "source-revision",
      config: {
        calling_defaults: {
          h1: { agent_id: "ag_codex_sdk", harnesses: { codex: { model: "gpt-6-sol" } } },
        },
      },
    };
    const target = { id: "p_2", name: "Other", config_revision: "target-revision", config: {} };
    getProjectMock.mockImplementation(async (id) => (id === "p_1" ? source : target));
    listProjectsMock.mockResolvedValue([source, target]);
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    hostsMock.mockReturnValue({ data: [{ ...LAPTOP, configured_harnesses: { codex: false } }] });
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    renderDialog();
    const copy = await openHarnessAction("project-settings-host-copy-h1-codex");
    await waitFor(() => expect(copy).not.toHaveAttribute("data-disabled"));
    fireEvent.click(copy);
    await screen.findByTestId("project-settings-copy-panel");
    expect(openCopyPreview()).toHaveTextContent("matching harness is unavailable");
    closeCopyPreview();
    expect(screen.getByRole("button", { name: "Apply selected fields" })).toBeDisabled();
    expect(patchDefaultsMock).not.toHaveBeenCalled();
  });

  async function openModelCopy(options: {
    sourceSet: Record<string, string>;
    targetSet?: Record<string, string>;
    targetAgent?: string;
    sourceModel?: string;
    targetModel?: string | null;
    targetNativeModel?: string;
  }) {
    const source = {
      id: "p_1",
      name: "Work",
      config_revision: "source-revision",
      config: {
        agent_id: "ag_codex_sdk",
        model: options.sourceModel ?? "m-fast",
        calling_defaults: {
          h1: { agent_id: "ag_codex_sdk", harnesses: { codex: options.sourceSet } },
        },
      },
    };
    const target = {
      id: "p_2",
      name: "Other",
      config_revision: "target-revision",
      config: {
        agent_id: "ag_codex_sdk",
        model: options.targetModel === null ? undefined : (options.targetModel ?? "m-slow"),
        calling_defaults: {
          h1: {
            agent_id: options.targetAgent ?? "ag_codex_sdk",
            harnesses: {
              codex: options.targetSet ?? {},
              ...(options.targetNativeModel
                ? { "codex-native": { model: options.targetNativeModel } }
                : {}),
            },
          },
        },
      },
    };
    getProjectMock.mockImplementation(async (id) => (id === "p_1" ? source : target));
    listProjectsMock.mockResolvedValue([source, target]);
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    hostsMock.mockReturnValue({ data: [{ ...LAPTOP, configured_harnesses: { codex: true } }] });
    availableAgentsMock.mockReturnValue({
      data: [codexSdkAgent(), codexSdkAgentWithId("ag_other")],
    });
    const catalog = [
      catalogRow("h1", "codex", [
        {
          id: "m-fast",
          isDefault: true,
          supportedReasoningEfforts: [{ reasoningEffort: "high" }],
          serviceTiers: [{ id: "priority", name: "Fast" }],
        },
        { id: "m-slow", supportedReasoningEfforts: [{ reasoningEffort: "high" }] },
      ]),
    ];
    listCatalogsMock.mockResolvedValue(catalog);
    syncCatalogsMock.mockResolvedValue(catalog);
    patchDefaultsMock.mockResolvedValue(target);
    renderDialog();
    const copy = await openHarnessAction("project-settings-host-copy-h1-codex");
    await waitFor(() => expect(copy).not.toHaveAttribute("data-disabled"));
    fireEvent.click(copy);
    await screen.findByTestId("project-settings-copy-panel");
    return { source, target };
  }

  const codexSdkAgentWithId = (id: string) => ({
    ...codexSdkAgent(),
    id,
    display_name: id,
  });

  it("validates copied effort and speed against the model after resetting target model inheritance", async () => {
    await openModelCopy({
      sourceSet: { effort: "high", speed: "fast" },
      targetSet: { model: "m-fast" },
    });
    const preview = openCopyPreview();
    expect(preview).toHaveTextContent("Apply: model, effort, permission");
    expect(preview).toHaveTextContent("Skip: speed unavailable");
    closeCopyPreview();
    fireEvent.click(screen.getByRole("button", { name: "Apply selected fields" }));
    await waitFor(() => expect(patchDefaultsMock).toHaveBeenCalledTimes(1));
    expect(patchDefaultsMock.mock.calls[0][1]).toMatchObject({
      fields: { model: null, effort: "high", permission: null },
    });
  });

  it("uses the retained target model when model copy is unchecked", async () => {
    await openModelCopy({
      sourceSet: { effort: "high", speed: "fast" },
      targetSet: { model: "m-fast" },
    });
    fireEvent.click(screen.getByTestId("project-settings-copy-field-model"));
    expect(openCopyPreview()).toHaveTextContent("Apply: effort, speed, permission");
    closeCopyPreview();
    fireEvent.click(screen.getByRole("button", { name: "Apply selected fields" }));
    await waitFor(() => expect(patchDefaultsMock).toHaveBeenCalledTimes(1));
    expect(patchDefaultsMock.mock.calls[0][1]).toMatchObject({
      fields: { effort: "high", speed: "fast", permission: null },
    });
  });

  it("ignores an SDK target's inert Native project model after model reset", async () => {
    await openModelCopy({
      sourceSet: { effort: "high", speed: "fast" },
      targetSet: { model: "m-fast" },
      targetModel: null,
      targetNativeModel: "m-slow",
    });
    expect(openCopyPreview()).toHaveTextContent("Apply: model, speed, permission, Agent");
    expect(screen.getByRole("dialog", { name: "Apply to which projects" })).toHaveTextContent(
      "Skip: effort unavailable",
    );
    closeCopyPreview();
  });

  it("uses an explicitly copied model for effort and speed", async () => {
    await openModelCopy({ sourceSet: { model: "m-fast", effort: "high", speed: "fast" } });
    expect(openCopyPreview()).toHaveTextContent("Apply: model, effort, speed, permission");
    closeCopyPreview();
  });

  it("always copies the default Agent when resolving the target legacy model", async () => {
    window.localStorage.setItem(
      "omnigent:calling-defaults",
      JSON.stringify({ h1: { codex: { model: "m-fast" } } }),
    );
    await openModelCopy({
      sourceSet: { effort: "high", speed: "fast" },
      targetAgent: "ag_other",
    });
    expect(openCopyPreview()).toHaveTextContent("Apply: model, effort, permission, Agent");
    expect(screen.getByRole("dialog", { name: "Apply to which projects" })).toHaveTextContent(
      "Skip: speed unavailable",
    );
    closeCopyPreview();
  });

  it("treats saved host and harness entries as equal regardless of their order", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/one"), entry("h2", "/opt/work/two")]);
    const h1 = {
      agent_id: "ag_codex_sdk",
      harnesses: { "claude-native": { model: "sonnet" }, codex: { model: "m-fast" } },
    };
    const saved = {
      id: "p_1",
      name: "Work",
      config_revision: "source-revision",
      config: { calling_defaults: { h2: { agent_id: "ag_codex_sdk" }, h1 } },
    };
    const fresh = {
      ...saved,
      config: {
        calling_defaults: {
          h1: {
            agent_id: "ag_codex_sdk",
            harnesses: { codex: { model: "m-fast" }, "claude-native": { model: "sonnet" } },
          },
          h2: { agent_id: "ag_codex_sdk" },
        },
      },
    };
    getProjectMock.mockResolvedValueOnce(saved).mockResolvedValue(fresh);
    listProjectsMock.mockResolvedValue([fresh]);
    renderDialog();
    const copy = await openHarnessAction("project-settings-host-copy-h1-codex");
    await waitFor(() => expect(copy).not.toHaveAttribute("data-disabled"));
    fireEvent.click(copy);
    expect(await screen.findByTestId("project-settings-copy-panel")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-settings-host-reset-model-h1"));
    expect(await openHarnessAction("project-settings-host-copy-h1-codex")).toHaveAttribute(
      "data-disabled",
    );
  });

  it("allows SDK targets with advisory needs-auth readiness", async () => {
    const source = {
      id: "p_1",
      name: "Work",
      config_revision: "source-revision",
      config: {
        calling_defaults: {
          h1: { agent_id: "ag_1", harnesses: { "claude-sdk": { model: "sonnet" } } },
        },
      },
    };
    const target = { id: "p_2", name: "Other", config_revision: "target-revision", config: {} };
    getProjectMock.mockImplementation(async (id) => (id === "p_1" ? source : target));
    listProjectsMock.mockResolvedValue([source, target]);
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    hostsMock.mockReturnValue({
      data: [{ ...LAPTOP, configured_harnesses: { "claude-sdk": "needs-auth" } }],
    });
    availableAgentsMock.mockReturnValue({ data: [pickerAgent()] });
    const catalog = [catalogRow("h1", "claude-sdk", [{ id: "sonnet" }])];
    listCatalogsMock.mockResolvedValue(catalog);
    syncCatalogsMock.mockResolvedValue(catalog);
    patchDefaultsMock.mockResolvedValue(target);
    renderDialog();
    const copy = await openHarnessAction("project-settings-host-copy-h1-claude-sdk");
    await waitFor(() => expect(copy).not.toHaveAttribute("data-disabled"));
    fireEvent.click(copy);
    await screen.findByTestId("project-settings-copy-panel");
    expect(openCopyPreview()).toHaveTextContent("Apply: model, effort, speed, permission");
    closeCopyPreview();
    fireEvent.click(screen.getByRole("button", { name: "Apply selected fields" }));
    await waitFor(() => expect(patchDefaultsMock).toHaveBeenCalledTimes(1));
  });

  it("blocks an open copy preview after the source model or Agent changes", async () => {
    await openModelCopy({ sourceSet: { model: "m-fast", effort: "high" } });
    await pickOption("project-settings-host-model-h1", "m-slow");
    expect(screen.getByRole("button", { name: "Apply selected fields" })).toBeDisabled();
    expect(screen.getByTestId("project-settings-copy-panel")).toHaveTextContent(
      "Save this project first",
    );
    expect(patchDefaultsMock).not.toHaveBeenCalled();
    // Return to the saved model, then edit the host Agent instead.
    await pickOption("project-settings-host-model-h1", "m-fast");
    await pickOption("project-settings-host-agent-h1", "ag_other");
    expect(screen.getByRole("button", { name: "Apply selected fields" })).toBeDisabled();
    expect(patchDefaultsMock).not.toHaveBeenCalled();
  });

  it("blocks an open master confirmation after the source draft changes", async () => {
    const source = {
      id: "p_1",
      name: "Work",
      config_revision: "source-revision",
      config: {
        calling_defaults: {
          h1: { agent_id: "ag_codex_sdk", harnesses: { codex: { model: "m-fast" } } },
        },
      },
    };
    getProjectMock.mockResolvedValue(source);
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    availableAgentsMock.mockReturnValue({ data: [codexSdkAgent()] });
    renderDialog();
    const master = await openHarnessAction("project-settings-host-master-h1-codex");
    await waitFor(() => expect(master).not.toHaveAttribute("data-disabled"));
    fireEvent.click(master);
    fireEvent.click(screen.getByTestId("project-settings-host-reset-model-h1"));
    expect(screen.getByRole("button", { name: "Save host defaults" })).toBeDisabled();
    expect(readCallingDefaults()).toEqual({});
  });

  it("edits orchestration inline, saves child_cap, and restores all to account settings (Scenario 15)", async () => {
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/example")]);
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await screen.findByTestId("project-orchestration-section");
    expect(screen.getByTestId("project-orchestration-summary-default")).toHaveTextContent(
      "Use account settings",
    );
    expect(screen.getByTestId("project-orchestration-toggle")).toHaveTextContent("Customize");

    fireEvent.click(screen.getByTestId("project-orchestration-toggle"));
    fireEvent.click(screen.getByTestId("project-orchestration-cap-custom"));
    fireEvent.change(screen.getByTestId("project-orchestration-cap-input"), {
      target: { value: "4" },
    });
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        orchestration: { child_cap: 4 },
      }),
    );

    updateMock.mockClear();
    fireEvent.click(screen.getByTestId("project-orchestration-restore-all"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith("p_1", {}));
  });

  it("handles blocked agents: offline picker disabled with removable chips, inherited *, Not installed, deleted id, and default exclusion (Scenario 16)", async () => {
    const offlineHost = { ...LAPTOP, status: "offline" as const };
    const readyAgent = pickerAgent({
      id: "ag_claude",
      name: "claude-native",
      display_name: "Claude Code",
      harness: "claude-native",
    });
    const unreadyAgent = pickerAgent({
      id: "ag_pi",
      name: "pi-native",
      display_name: "Pi",
      harness: "pi-native",
    });
    const blockedOnline = pickerAgent({
      id: "ag_codex",
      name: "codex-native",
      display_name: "Codex",
      harness: "codex-native",
    });
    hostsMock.mockReturnValue({
      data: [
        { ...offlineHost, configured_harnesses: { "claude-native": true, "codex-native": true } },
        { ...DESKTOP, configured_harnesses: { "claude-native": true, "codex-native": true } },
      ],
    });
    availableAgentsMock.mockReturnValue({ data: [readyAgent, unreadyAgent, blockedOnline] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/one"), entry("h2", "/opt/work/two")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        calling_defaults: { h1: { agent_id: "ag_claude" } },
        blocked_agents: {
          "*": ["ag_pi"],
          h1: ["ag_codex", "ag_deleted_99"],
        },
      },
    });
    renderDialog();
    await screen.findByTestId("project-settings-blocked-section-h1");
    expect(screen.getByTestId("project-settings-host-blocked-count-h1")).toHaveTextContent(
      "Blocked 3",
    );
    expect(screen.getByTestId("project-settings-blocked-add-h1")).toBeDisabled();
    expect(screen.getByTestId("project-settings-blocked-disabled-reason-h1")).toBeInTheDocument();
    expect(screen.getByTestId("project-settings-blocked-inherited-h1-ag_pi")).toHaveTextContent(
      "All hosts",
    );
    expect(
      screen.queryByTestId("project-settings-blocked-remove-h1-ag_pi"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("project-settings-blocked-chip-h1-ag_deleted_99")).toHaveTextContent(
      "ag_deleted_99",
    );
    fireEvent.click(screen.getByTestId("project-settings-blocked-remove-h1-ag_deleted_99"));
    expect(
      screen.queryByTestId("project-settings-blocked-chip-h1-ag_deleted_99"),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        calling_defaults: { h1: { agent_id: "ag_claude" } },
        blocked_agents: {
          "*": ["ag_pi"],
          h1: ["ag_codex"],
        },
      }),
    );
  });

  it("skips injecting a draft-blocked host template in one Save and shows the notice (Scenario 25)", async () => {
    const agAgent = pickerAgent({
      id: "ag_antigravity",
      name: "antigravity-native",
      display_name: "Antigravity",
      harness: "antigravity-native",
    });
    const claude = claudeAgent();
    hostsMock.mockReturnValue({
      data: [
        {
          ...LAPTOP,
          configured_harnesses: { "claude-native": true, "antigravity-native": true },
        },
      ],
    });
    availableAgentsMock.mockReturnValue({ data: [claude, agAgent] });
    listEntriesMock.mockResolvedValue([]);
    getProjectMock.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    putEntryMock.mockResolvedValue({
      host_id: "h1",
      workspace: "/picked/dir",
      host_agent_id: "ag_antigravity",
      checked: true,
      updated_at: null,
    });
    renderDialog();
    await screen.findByTestId("project-settings-add-host");
    await pickOption("project-settings-add-host", "Laptop");
    fireEvent.click(screen.getByTestId("project-settings-entry-browse-h1"));
    fireEvent.click(screen.getByRole("button", { name: "pick dir" }));
    fireEvent.click(screen.getByTestId("project-settings-blocked-add-h1"));
    fireEvent.click(await screen.findByTestId("project-settings-blocked-option-h1-ag_antigravity"));
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        blocked_agents: { h1: ["ag_antigravity"] },
      }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "New project agent unavailable on this host",
    );
  });

  it("keeps overlapping host-level blocked agent removable even when also blocked on All hosts", async () => {
    const pi = pickerAgent({
      id: "ag_pi",
      name: "pi-native",
      display_name: "Pi",
      harness: "pi-native",
    });
    hostsMock.mockReturnValue({
      data: [{ ...LAPTOP, configured_harnesses: { "pi-native": true } }],
    });
    availableAgentsMock.mockReturnValue({ data: [pi] });
    listEntriesMock.mockResolvedValue([entry("h1", "/opt/work/one")]);
    getProjectMock.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        blocked_agents: {
          "*": ["ag_pi"],
          h1: ["ag_pi"],
        },
      },
    });
    renderDialog();
    const chip = await screen.findByTestId("project-settings-blocked-chip-h1-ag_pi");
    expect(chip).toHaveTextContent("Pi");
    expect(chip).toHaveTextContent("All hosts");
    fireEvent.click(screen.getByTestId("project-settings-blocked-remove-h1-ag_pi"));
    expect(screen.queryByTestId("project-settings-blocked-chip-h1-ag_pi")).not.toBeInTheDocument();
    expect(screen.getByTestId("project-settings-blocked-inherited-h1-ag_pi")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("p_1", {
        blocked_agents: { "*": ["ag_pi"] },
      }),
    );
  });
});
