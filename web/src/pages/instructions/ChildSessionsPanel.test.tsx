import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as RegistryModule from "@/hooks/useAgentRegistry";
import type * as AgentLabelsModule from "@/lib/agentLabels";

const { queuePatchMock } = vi.hoisted(() => ({ queuePatchMock: vi.fn() }));
const { acknowledgedPatchMock } = vi.hoisted(() => ({
  acknowledgedPatchMock: vi.fn<() => Promise<void>>(),
}));
const { fetchMock } = vi.hoisted(() => ({ fetchMock: vi.fn() }));
vi.mock("@/lib/identity", () => ({
  authenticatedFetch: fetchMock,
  getCurrentUserId: () => "alice",
  subscribeIdentity: () => () => {},
}));
vi.mock("@/lib/userPreferencesSync", () => ({
  queueUserPreferencePatch: queuePatchMock,
  queueAcknowledgedUserPreferencePatch: acknowledgedPatchMock,
  USER_PREFERENCES_PATCH_REJECTED_EVENT: "omnigent:user-preference-rejected",
}));
vi.mock("@/lib/agentLabels", async (original) => ({
  ...(await original<typeof AgentLabelsModule>()),
  useHarnessCatalog: (select: (catalog: unknown) => unknown) =>
    select({
      capabilitiesByHarness: {
        "claude-native": { native_agent_key: "claude" },
        "codex-native": { native_agent_key: "codex" },
        "kite-native": { native_agent_key: "kite" },
        polly: { native_agent_key: null },
      },
    }),
}));
vi.mock("@/hooks/useAgentRegistry", async (original) => ({
  ...(await original<typeof RegistryModule>()),
  SECTION_LABELS: {
    yours: "Your agents",
    native: "Native CLI",
    sdk: "SDK",
    acp: "ACP",
    builtin: "Built-in agents",
    other: "Other",
  },
  SECTION_ORDER: ["yours", "native", "sdk", "acp", "builtin", "other"],
  SECTION_GLOSSES: {},
  useAgentRegistry: () => ({
    items: [
      {
        key: "harness:claude-native",
        label: "Claude Code",
        section: "native",
        harness: "claude-native",
        description: null,
        deployed: true,
        source: "builtin",
      },
      {
        key: "harness:codex-native",
        label: "Codex",
        section: "native",
        harness: "codex-native",
        description: null,
        deployed: true,
        source: "builtin",
      },
      {
        key: "harness:kite-native",
        label: "Kite",
        section: "native",
        harness: "kite-native",
        description: null,
        deployed: true,
        source: "builtin",
      },
      {
        key: "harness:polly",
        label: "Polly",
        section: "builtin",
        harness: "polly",
        description: null,
        deployed: true,
        source: "builtin",
      },
    ],
    isLoading: false,
    isError: false,
    retry: vi.fn(),
  }),
}));

// QuotaPreferencesSettings also reads available agents and calling-default
// catalogs; the panels here do not depend on either list.
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: () => ({ data: [] }),
}));
vi.mock("@/lib/callingDefaultsApi", () => ({
  listCallingDefaultCatalogs: async () => [],
}));

import { ChildSessionsPanel } from "./ChildSessionsPanel";
import { QuotaPreferencesSettings } from "@/pages/usageBoard/QuotaPreferencesSettings";
import { readChildIdlePreferences, writeChildIdlePreferences } from "@/lib/childIdlePreferences";
import {
  readSessionCollabPreferences,
  SESSION_COLLAB_DEFAULTS,
  writeSessionCollabPreferences,
} from "@/lib/sessionCollabPreferences";

function renderQuotaSettings() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <QuotaPreferencesSettings />
    </QueryClientProvider>,
  );
}

it("preserves an unsaved quota draft across unrelated storage notifications", () => {
  renderQuotaSettings();
  const tight = screen.getByRole("textbox", { name: /Tight below/ });
  fireEvent.change(tight, { target: { value: "60" } });
  fireEvent(window, new StorageEvent("storage", { key: "theme" }));
  expect(tight).toHaveValue("60");
});

beforeEach(() => {
  acknowledgedPatchMock.mockResolvedValue(undefined);
  fetchMock.mockResolvedValue({
    ok: true,
    json: async () => ({ instructions: "Collect results first." }),
  });
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  queuePatchMock.mockReset();
  acknowledgedPatchMock.mockReset();
  fetchMock.mockReset();
});

function renderChildPanel() {
  const view = render(
    <MemoryRouter>
      <ChildSessionsPanel />
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByText("Check-in instructions", { selector: "summary" }));
  return view;
}

describe("ChildSessionsPanel", () => {
  it("saves quota preferences independently of idle reminders", async () => {
    render(
      <MemoryRouter>
        <ChildSessionsPanel />
      </MemoryRouter>,
    );
    const recovery = screen.getByRole("region", { name: "Quota recovery" });
    const report = within(recovery).getByRole("switch", {
      name: "Report quota stops to the parent",
    });
    const hours = within(recovery).getByRole("textbox", { name: "Maximum automatic wait" });
    expect(report).toBeChecked();
    expect(hours).toHaveValue("12");
    fireEvent.click(report);
    fireEvent.change(hours, { target: { value: "8" } });
    fireEvent.click(within(recovery).getByRole("button", { name: "Save quota settings" }));
    expect(await within(recovery).findByRole("status")).toHaveTextContent(
      "Saved quota preferences",
    );
    expect(readChildIdlePreferences()).toMatchObject({
      enabled: false,
      quotaReportToMother: false,
      quotaMaxWaitHours: 8,
    });
  });

  it("shows a rejected quota save beside the quota controls", async () => {
    acknowledgedPatchMock.mockRejectedValueOnce(new Error("Quota settings were rejected."));
    render(
      <MemoryRouter>
        <ChildSessionsPanel />
      </MemoryRouter>,
    );
    const recovery = screen.getByRole("region", { name: "Quota recovery" });
    const hours = within(recovery).getByRole("textbox", { name: "Maximum automatic wait" });
    fireEvent.change(hours, { target: { value: "8" } });
    fireEvent.click(within(recovery).getByRole("button", { name: "Save quota settings" }));
    expect(await within(recovery).findByRole("alert")).toHaveTextContent(
      "Quota settings were rejected.",
    );
    expect(hours).toHaveValue("8");
    expect(readChildIdlePreferences().quotaMaxWaitHours).toBe(12);
  });

  it("loads the default and saves custom, opt-out and reset without dropping idle settings", async () => {
    writeChildIdlePreferences({
      ...readChildIdlePreferences(),
      minGapSeconds: 7200,
      enabled: true,
    });
    renderChildPanel();
    const editor = screen.getByRole("textbox", { name: "Check-in instructions" });
    await waitFor(() => expect(editor).toHaveValue("Collect results first."));
    expect(fetchMock).toHaveBeenCalledWith("/v1/child-checkin/defaults", expect.any(Object));
    expect(screen.getByText("22 / 16000 characters")).toBeInTheDocument();
    fireEvent.change(editor, { target: { value: "Custom 😀" } });
    expect(screen.getByText("8 / 16000 characters")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save check-in instructions" }));
    expect(readChildIdlePreferences()).toMatchObject({
      checkinInstructions: "Custom 😀",
      minGapSeconds: 7200,
      enabled: true,
    });
    fireEvent.click(screen.getByRole("button", { name: "Send no instructions" }));
    fireEvent.click(screen.getByRole("button", { name: "Save check-in instructions" }));
    expect(readChildIdlePreferences().checkinInstructions).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Reset to default" }));
    expect(editor).toHaveValue("Collect results first.");
    fireEvent.click(screen.getByRole("button", { name: "Save check-in instructions" }));
    expect(queuePatchMock).toHaveBeenLastCalledWith(
      "child_idle",
      expect.objectContaining({ checkinInstructions: null, minGapSeconds: 7200 }),
    );
    writeChildIdlePreferences({ ...readChildIdlePreferences(), checkinInstructions: "Keep me" });
    writeChildIdlePreferences({ ...readChildIdlePreferences(), enabled: false });
    expect(readChildIdlePreferences().checkinInstructions).toBe("Keep me");
  });

  it("rejects blank-only and overlong drafts and reports an instruction save rejection", async () => {
    renderChildPanel();
    const editor = screen.getByRole("textbox", { name: "Check-in instructions" });
    await waitFor(() => expect(editor).toBeEnabled());
    for (const value of ["   ", "x".repeat(16001)]) {
      fireEvent.change(editor, { target: { value } });
      fireEvent.click(screen.getByRole("button", { name: "Save check-in instructions" }));
      expect(screen.getByRole("alert")).toBeInTheDocument();
      expect(queuePatchMock).not.toHaveBeenCalled();
    }
    fireEvent.change(editor, { target: { value: "Collect" } });
    fireEvent.click(screen.getByRole("button", { name: "Save check-in instructions" }));
    fireEvent(
      window,
      new CustomEvent("omnigent:user-preference-rejected", { detail: { namespace: "child_idle" } }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent("server rejected these check-in settings");
  });

  it("retries failed default loading", async () => {
    fetchMock.mockRejectedValueOnce(new Error("offline"));
    renderChildPanel();
    await screen.findByText(/Could not load default instructions/);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.getByRole("textbox", { name: "Check-in instructions" })).toHaveValue(
        "Collect results first.",
      ),
    );
  });

  it("keeps unsaved instructions through preference hydration and unrelated storage events", async () => {
    renderChildPanel();
    const editor = screen.getByRole("textbox", { name: "Check-in instructions" });
    await waitFor(() => expect(editor).toBeEnabled());
    fireEvent.change(editor, { target: { value: "Unsaved draft" } });
    fireEvent(window, new Event("omnigent:child-idle-changed"));
    expect(editor).toHaveValue("Unsaved draft");
    fireEvent(window, new StorageEvent("storage", { key: "unrelated" }));
    expect(editor).toHaveValue("Unsaved draft");
    writeChildIdlePreferences({ ...readChildIdlePreferences(), enabled: true });
    expect(editor).toHaveValue("Unsaved draft");
    fireEvent.click(screen.getByRole("button", { name: "Save check-in instructions" }));
    expect(readChildIdlePreferences()).toMatchObject({
      checkinInstructions: "Unsaved draft",
      enabled: true,
    });
    fireEvent.change(editor, { target: { value: "Newer unsaved draft" } });
    fireEvent(
      window,
      new CustomEvent("omnigent:user-preference-rejected", {
        detail: { namespace: "child_idle", status: 422 },
      }),
    );
    expect(editor).toHaveValue("Newer unsaved draft");
    expect(screen.getByRole("alert")).toHaveTextContent("server rejected these check-in settings");
  });

  it("refreshes a clean editor when a rejected save is rolled back by the server", async () => {
    renderChildPanel();
    const editor = screen.getByRole("textbox", { name: "Check-in instructions" });
    await waitFor(() => expect(editor).toBeEnabled());
    fireEvent.change(editor, { target: { value: "Saved draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Save check-in instructions" }));
    fireEvent(window, new StorageEvent("storage", { key: "unrelated" }));
    expect(editor).toHaveValue("Saved draft");
    fireEvent(
      window,
      new CustomEvent("omnigent:user-preference-rejected", {
        detail: { namespace: "child_idle", status: 422 },
      }),
    );
    expect(editor).toHaveValue("Saved draft");
    fireEvent(window, new Event("omnigent:child-idle-changed"));
    expect(editor).toHaveValue("Saved draft");
    writeChildIdlePreferences({
      ...readChildIdlePreferences(),
      checkinInstructions: "Server value",
    });
    await waitFor(() => expect(editor).toHaveValue("Server value"));
  });

  it("moves quota controls without dropping child or collaboration preferences", () => {
    writeSessionCollabPreferences({ ...SESSION_COLLAB_DEFAULTS, relayDepthMax: 3, childCap: 4 });
    renderQuotaSettings();
    fireEvent.change(screen.getByRole("textbox", { name: /Tight below/ }), {
      target: { value: "45.5" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: /Low below/ }), {
      target: { value: "15" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: /Remaining quota floor/ }), {
      target: { value: "0" },
    });
    fireEvent.click(screen.getByText("Deciding period"));
    fireEvent.change(screen.getByRole("textbox", { name: "All products" }), {
      target: { value: "5h" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add exception" }));
    fireEvent.click(screen.getByRole("button", { name: /Claude Code.*Native CLI/ }));
    fireEvent.change(screen.getByRole("textbox", { name: /Claude Code period/ }), {
      target: { value: "7d" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save quota display" }));

    expect(readSessionCollabPreferences()).toMatchObject({
      relayDepthMax: 3,
      childCap: 4,
      quotaTightBelowPct: 45.5,
      quotaLowBelowPct: 15,
      quotaFloorPct: 0,
      quotaPeriodDefault: "5h",
      quotaPeriods: { claude: "7d" },
    });
    expect(queuePatchMock).toHaveBeenLastCalledWith(
      "session_collab",
      expect.objectContaining({ quotaTightBelowPct: 45.5, quotaLowBelowPct: 15 }),
    );
    expect(screen.getByRole("status")).toHaveTextContent("Saved preferences.");
  });

  it("keeps legacy exceptions and offers a registry plugin without twelve inputs", () => {
    writeSessionCollabPreferences({
      ...SESSION_COLLAB_DEFAULTS,
      quotaPeriods: { codex: "7d" },
    });
    renderQuotaSettings();
    fireEvent.click(screen.getByText("Deciding period"));
    expect(screen.getByRole("textbox", { name: "All products" })).toHaveValue("");
    expect(screen.getByText("7d")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit Codex" })).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: /Claude Code period/ })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Add exception" }));
    fireEvent.click(screen.getByRole("button", { name: /Kite.*Native CLI/ }));
    fireEvent.change(screen.getByRole("textbox", { name: /Kite period/ }), {
      target: { value: "month" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save quota display" }));
    expect(readSessionCollabPreferences()).toMatchObject({
      quotaPeriodDefault: null,
      quotaPeriods: { codex: "7d", kite: "month" },
    });
  });

  it("requires a period before saving an added exception", () => {
    renderQuotaSettings();
    fireEvent.click(screen.getByText("Deciding period"));
    fireEvent.click(screen.getByRole("button", { name: "Add exception" }));
    fireEvent.click(screen.getByRole("button", { name: /Kite.*Native CLI/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save quota display" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Enter a period for each exception");
    expect(queuePatchMock).not.toHaveBeenCalled();
  });

  it("keeps invalid thresholds in the draft until corrected", () => {
    renderQuotaSettings();
    fireEvent.change(screen.getByRole("textbox", { name: /Low below/ }), {
      target: { value: "60" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save quota display" }));
    expect(screen.getByRole("alert")).toHaveTextContent("0 < low < tight");
    expect(readSessionCollabPreferences()).toEqual(SESSION_COLLAB_DEFAULTS);
    expect(queuePatchMock).not.toHaveBeenCalled();

    fireEvent.change(screen.getByRole("textbox", { name: /Low below/ }), {
      target: { value: "10" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save quota display" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(readSessionCollabPreferences().quotaLowBelowPct).toBe(10);
  });

  it("reports a server rejection after a local save", () => {
    renderChildPanel();
    fireEvent.change(screen.getByRole("textbox", { name: "Open children per parent" }), {
      target: { value: "2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save child settings" }));
    fireEvent(
      window,
      new CustomEvent("omnigent:user-preference-rejected", {
        detail: { namespace: "session_collab", status: 422 },
      }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent("server rejected");
  });

  it("points standing approval defaults to centralized Settings", () => {
    renderChildPanel();
    expect(screen.getByTestId("standing-approval-moved-hint")).toHaveTextContent(
      "Settings → General → Permissions & Approvals",
    );
    expect(screen.queryByTestId("standing-approval-defaults")).toBeNull();
  });
});
