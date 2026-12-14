import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Host } from "@/hooks/useHosts";
import type { CallingDefaultsCatalogRow } from "@/lib/callingDefaultsApi";
import {
  callingDefaultsPatch,
  patchCallingDefaults,
  readCallingDefaults,
  useCallingDefaults,
  type CallingDefaultsTable,
} from "@/lib/callingDefaults";
import { AgentDefaultsTable, type AgentField } from "./AgentDefaultsTable";
import { writeAgentBadgePreferences } from "@/lib/agentBadgePreferences";
import validityCases from "@/lib/__fixtures__/callingDefaultValidity.json";

const { queuePatch } = vi.hoisted(() => ({ queuePatch: vi.fn() }));
vi.mock("@/lib/userPreferencesSync", () => ({ queueUserPreferencePatch: queuePatch }));
const hosts: Host[] = [
  {
    host_id: "desktop",
    name: "Desktop",
    owner: "local",
    status: "online",
    platform: "darwin",
    configured_harnesses: { "codex-native": true, "claude-native": true },
  },
  {
    host_id: "server",
    name: "Server",
    owner: "local",
    status: "offline",
    platform: "linux",
    configured_harnesses: { "codex-native": true, "claude-native": true },
  },
];
const EMPTY_CATALOGS: CallingDefaultsCatalogRow[] = [];

function Table({
  field = "permission",
  hostList = hosts,
  catalogs = EMPTY_CATALOGS,
}: {
  field?: AgentField;
  hostList?: Host[];
  catalogs?: CallingDefaultsCatalogRow[];
}) {
  const master = useCallingDefaults();
  return (
    <AgentDefaultsTable
      hosts={hostList}
      master={master}
      field={field}
      catalogs={catalogs}
      onChange={(next) => patchCallingDefaults(callingDefaultsPatch(master, next))}
    />
  );
}

function seed(master: CallingDefaultsTable) {
  localStorage.setItem("omnigent:calling-defaults", JSON.stringify(master));
}

async function choose(value: string) {
  const picker = screen.getByRole("combobox", { name: "Permission" });
  const user = userEvent.setup();
  await user.click(picker);
  if (picker instanceof HTMLInputElement) {
    await user.clear(picker);
    fireEvent.change(picker, { target: { value } });
  }
  await user.click(
    await screen.findByRole("option", {
      name: (name) => name.startsWith(value),
    }),
  );
  await waitFor(() => expect(picker).toHaveAttribute("aria-expanded", "false"));
}

afterEach(() => {
  cleanup();
  localStorage.clear();
  queuePatch.mockReset();
});

describe("agent layered defaults", () => {
  it("keeps a saved model when the catalog is unavailable and refreshes only on request", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    const onChange = vi.fn();
    render(
      <AgentDefaultsTable
        hosts={[hosts[0]]}
        master={{ desktop: { "codex-native": { model: "saved-model", speed: "fast" } } }}
        field="model"
        catalogs={[]}
        onChange={onChange}
        onRefreshCatalog={refresh}
      />,
    );
    fireEvent.click(screen.getByTestId("layered-cell-codex-native-desktop"));
    expect(screen.getByText("Model catalog unavailable")).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent("saved-model");
    expect(screen.queryByRole("textbox", { name: "Model" })).toBeNull();
    expect(refresh).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Refresh models" }));
    expect(refresh).toHaveBeenCalledWith("desktop", "codex-native");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Refresh models" })).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onChange.mock.calls[0][0].desktop["codex-native"]).toEqual({
      model: "saved-model",
      speed: "fast",
    });
  }, 15_000);

  it("cannot promote a newly selected model after refresh removes it", async () => {
    const before = {
      host_id: "desktop",
      harness: "codex-native",
      models: [{ id: "replacement" }],
      fetched_at: 123,
      stale: false,
      error: null,
    };
    const { rerender } = render(<Table field="model" catalogs={[before]} />);
    fireEvent.click(screen.getByTestId("layered-cell-codex-native-desktop"));
    fireEvent.click(screen.getByRole("combobox", { name: "Model" }));
    fireEvent.click(await screen.findByRole("option", { name: "replacement" }));
    expect(screen.getByRole("button", { name: "Use on all hosts" })).toBeEnabled();
    rerender(<Table field="model" catalogs={[{ ...before, models: [] }]} />);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Use on all hosts" })).toBeNull();
  }, 15_000);

  it.each(
    validityCases.flatMap((testCase) =>
      Object.entries(testCase.expected).map(([field, value]) => ({ ...testCase, field, value })),
    ),
  )("matches resolve_calling: $name ($field)", ({ harness, row, cell, level, field, value }) => {
    seed({ "*": { [harness]: row }, desktop: { [harness]: cell } });
    render(
      <Table
        field={field as AgentField}
        hostList={[{ ...hosts[0], configured_harnesses: { [harness]: true } }]}
      />,
    );
    const displayed = screen.getByTestId(`layered-cell-${harness}-desktop`);
    expect(displayed).toHaveTextContent(new RegExp(value!, "i"));
    expect(displayed).toHaveAccessibleName(
      level === "cell" ? /From This cell/ : /From .+ on all hosts/,
    );
  });

  it.each([true, false])("shows the SDK name and details with badges enabled=%s", (enabled) => {
    writeAgentBadgePreferences({
      version: 1,
      enabled,
      entries: { ag_sdk: { label: "XS", borderColor: "#ffaa00", textColor: "theme" } },
    });
    render(
      <MemoryRouter>
        <AgentDefaultsTable
          hosts={[{ ...hosts[0], configured_harnesses: { "codex-native": true, codex: true } }]}
          master={{}}
          field="model"
          catalogs={[]}
          harnesses={["codex-native", "codex"]}
          agentIds={{ "codex-native": "ag_native", codex: "ag_sdk" }}
          linkToDetails
          visibleHostId="desktop"
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(screen.getByRole("link", { name: "Codex SDK details" })).toHaveAttribute(
      "href",
      "/settings/agents/codex?host=desktop",
    );
    expect(screen.getByRole("link", { name: "Codex SDK details" })).toHaveAccessibleDescription(
      "SDK",
    );
    const name = screen.getByText("Codex SDK");
    expect(name.closest(".sr-only")).toBeNull();
    const sdkRow = name.closest("tr")!;
    const nativeRow = sdkRow.previousElementSibling as HTMLElement;
    expect(within(nativeRow).getByText("Codex")).toBeVisible();
    expect(within(nativeRow).queryByTestId("agent-name-mark")).toBeNull();
    expect(name.closest(".pl-4")).toBeNull();
    expect(within(sdkRow).getByTestId("agent-name-mark")).toHaveTextContent("SDK");
    expect(screen.queryByTestId("agent-name-badge")?.textContent ?? null).toBe(
      enabled ? "XS" : null,
    );
  });

  it.each(["speed", "effort"] as const)(
    "shows the saved cell %s before the catalog is cached instead of its row default",
    (field) => {
      const value = field === "speed" ? "fast" : "high";
      seed({
        "*": { "codex-native": { [field]: field === "speed" ? "standard" : "low" } },
        desktop: { "codex-native": { [field]: value } },
      });
      render(<Table field={field} />);
      const cell = screen.getByTestId("layered-cell-codex-native-desktop");
      expect(cell).toHaveTextContent(new RegExp(value, "i"));
      expect(cell).toHaveAccessibleName(/From This cell/);
      expect(cell).not.toHaveTextContent(field === "speed" ? "Standard" : "Low");
    },
  );

  it("writes the same cell from agent details and shows an installed agent's shared value read-only", async () => {
    const change = vi.fn();
    const props = {
      hosts,
      master: {
        desktop: {
          "claude-native": { permission: "default" },
          codex: { permission: "acceptEdits" },
        },
      },
      catalogs: [],
      harnesses: ["claude-native"],
      field: "permission" as const,
      onChange: change,
    };
    const view = render(
      <AgentDefaultsTable
        {...props}
        detail={{ harness: "claude-native", host: "desktop", readOnly: true }}
      />,
    );
    expect(screen.getByText("Manual")).toBeVisible();
    expect(screen.queryByRole("button")).toBeNull();
    view.rerender(
      <AgentDefaultsTable {...props} detail={{ harness: "claude-native", host: "desktop" }} />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Edit Permission on/ }));
    await choose("Plan");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(change).toHaveBeenCalledWith(
      {
        desktop: { "claude-native": { permission: "plan" }, codex: { permission: "acceptEdits" } },
      },
      props.master,
    );
  });

  it("keeps the opened baseline and waits for the save acknowledgement", async () => {
    const original = { desktop: { "claude-native": { permission: "default" } } };
    let fail!: (error: Error) => void;
    const change = vi.fn(
      (_next: CallingDefaultsTable, _before: CallingDefaultsTable) =>
        new Promise<void>((_resolve, reject) => {
          fail = reject;
        }),
    );
    const props = {
      hosts,
      catalogs: [],
      harnesses: ["claude-native"],
      field: "permission" as const,
      onChange: change,
    };
    const view = render(<AgentDefaultsTable {...props} master={original} />);
    fireEvent.click(screen.getByTestId("layered-cell-claude-native-desktop"));
    await choose("Plan");
    view.rerender(
      <AgentDefaultsTable
        {...props}
        master={{ desktop: { "claude-native": { permission: "acceptEdits" } } }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(change.mock.calls[0][1]).toEqual(original);
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
    fail(new Error("Calling defaults changed"));
    expect(await screen.findByText("Calling defaults changed")).toBeInTheDocument();
  });

  it("keeps a saved speed override visible when a cached catalog omits its tier", () => {
    seed({
      "*": { "codex-native": { speed: "standard" } },
      desktop: { "codex-native": { model: "code", speed: "fast" } },
    });
    render(
      <Table
        field="speed"
        catalogs={[
          {
            host_id: "desktop",
            harness: "codex-native",
            models: [{ id: "code" }],
            fetched_at: 1,
            stale: true,
            error: "Could not refresh",
          },
        ]}
      />,
    );
    const cell = screen.getByTestId("layered-cell-codex-native-desktop");
    expect(cell).toHaveTextContent(/fast/i);
    expect(cell).toHaveAccessibleName(/From This cell/);
    fireEvent.click(cell);
    expect(screen.getByRole("combobox", { name: "Speed" })).toHaveTextContent("Unavailable (fast)");
  });

  it("discards the previous field's editor before opening a Permission editor", () => {
    seed({ desktop: { "codex-native": { model: "code", effort: "medium" } } });
    const catalogs: CallingDefaultsCatalogRow[] = [
      {
        host_id: "desktop",
        harness: "codex-native",
        fetched_at: 1,
        stale: false,
        error: null,
        models: [{ id: "code", supportedReasoningEfforts: [{ reasoningEffort: "medium" }] }],
      },
    ];
    const { rerender } = render(<Table field="effort" catalogs={catalogs} />);
    fireEvent.click(screen.getByTestId("layered-cell-codex-native-desktop"));
    expect(screen.getByRole("combobox", { name: "Thinking" })).toHaveTextContent("Medium");
    rerender(<Table field="permission" catalogs={catalogs} />);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("layered-col-desktop"));
    expect(screen.getAllByRole("combobox", { name: "Permission" })).toHaveLength(1);
    expect(screen.queryByText("Unavailable (medium)")).not.toBeInTheDocument();
    expect(readCallingDefaults().desktop["codex-native"]).toEqual({
      model: "code",
      effort: "medium",
    });
  });

  it("offers SDK thinking choices for the model inherited from Native", async () => {
    seed({ desktop: { "codex-native": { model: "model-b" }, codex: { effort: "high" } } });
    render(
      <Table
        field="effort"
        hostList={[
          {
            ...hosts[0],
            configured_harnesses: { "codex-native": true, codex: true },
          },
        ]}
        catalogs={[
          {
            host_id: "desktop",
            harness: "codex",
            fetched_at: 1,
            stale: false,
            error: null,
            models: [
              {
                id: "model-a",
                isDefault: true,
                supportedReasoningEfforts: [{ reasoningEffort: "low" }],
              },
              {
                id: "model-b",
                supportedReasoningEfforts: [
                  { reasoningEffort: "medium" },
                  { reasoningEffort: "high" },
                ],
              },
            ],
          },
        ]}
      />,
    );
    const cell = screen.getByTestId("layered-cell-codex-desktop");
    expect(cell).toHaveTextContent("High");
    fireEvent.click(cell);
    fireEvent.click(screen.getByRole("combobox", { name: "Thinking" }));
    expect(await screen.findByRole("option", { name: "High" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Low" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Medium" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(readCallingDefaults().desktop).toEqual({
      "codex-native": { model: "model-b" },
      codex: { effort: "medium" },
    });
    expect(cell).toHaveTextContent("Medium");
  });

  it("shows skipped agents at a marked host and never offers Full access on totals", async () => {
    seed({
      "*": { "codex-native": { permission: "approve-for-me" } },
      desktop: { "*": { permission: "edit-automatic", host_wins: true } },
    });
    render(<Table />);
    expect(screen.getByTestId("layered-cell-codex-native-desktop")).toHaveTextContent(
      "Approve for me",
    );
    fireEvent.click(screen.getByTestId("layered-col-desktop"));
    expect(screen.getByText("Skipped on: Codex")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("combobox", { name: "Permission" }));
    expect(screen.queryByRole("option", { name: /Full access/i })).not.toBeInTheDocument();
    fireEvent.click(await screen.findByRole("option", { name: "Read only" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(readCallingDefaults().desktop["*"]).toEqual({
      permission: "read-only",
      host_wins: true,
    });
    expect(screen.getByTestId("layered-cell-codex-native-desktop")).toHaveTextContent("Read Only");
    expect(screen.getByTestId("layered-col-desktop")).toHaveAccessibleName(/Host wins|Desktop/);
  });

  it("promotes one cell to every host and one Undo restores both original values", () => {
    const before = {
      desktop: { "codex-native": { effort: "high", model: "first", speed: "fast" } },
      server: { "codex-native": { model: "second", permission: "read-only" } },
    };
    seed(before);
    render(<Table field="model" />);
    fireEvent.click(screen.getByTestId("layered-cell-codex-native-desktop"));
    fireEvent.click(screen.getByRole("button", { name: "Use on all hosts" }));
    expect(queuePatch).toHaveBeenCalledTimes(1);
    expect(readCallingDefaults()).toEqual({
      "*": { "codex-native": { model: "first" } },
      desktop: { "codex-native": { effort: "high", speed: "fast" } },
      server: { "codex-native": { permission: "read-only" } },
    });
    expect(screen.getByTestId("layered-cell-codex-native-server")).toHaveTextContent("first");
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(readCallingDefaults()).toEqual({ ...before, "*": {} });
    expect(queuePatch).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("layered-cell-codex-native-server")).toHaveTextContent("second");
  });

  it("keeps an equal row saved until Use inherited explicitly clears it", () => {
    seed({ "*": { "*": { permission: "manual" }, "claude-native": { permission: "default" } } });
    render(<Table />);
    fireEvent.click(screen.getByTestId("layered-row-claude-native"));
    expect(screen.getByText("Saved here")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Use inherited" }));
    expect(readCallingDefaults()["*"]["claude-native"]).toEqual({});
    expect(readCallingDefaults()["*"]["*"]).toEqual({ permission: "manual" });
  });

  it("clears only the active field below a header and restores it with Undo", () => {
    seed({
      "*": {
        "*": { permission: "manual" },
        "codex-native": { permission: "approve-for-me", model: "row-model" },
      },
      desktop: {
        "*": { host_wins: true },
        "codex-native": { permission: "read-only", effort: "high" },
      },
    });
    const before = readCallingDefaults();
    render(<Table />);
    fireEvent.click(screen.getByTestId("layered-corner"));
    fireEvent.click(screen.getByRole("button", { name: "Clear 3 values" }));
    expect(readCallingDefaults()).toEqual({
      "*": { "*": { permission: "manual" }, "codex-native": { model: "row-model" } },
      desktop: { "*": {}, "codex-native": { effort: "high" } },
    });
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(readCallingDefaults()).toEqual(before);
  });

  it("does not list reserved keys and keeps Windows Native cells read-only", () => {
    seed({ "*": { "*": { permission: "manual" } } });
    render(
      <Table
        hostList={[
          { ...hosts[0], platform: "win32" },
          { ...hosts[1], host_id: "*", name: "Reserved" },
        ]}
      />,
    );
    expect(screen.queryByTestId("layered-row-*")).not.toBeInTheDocument();
    expect(screen.queryByTestId("layered-col-*")).not.toBeInTheDocument();
    expect(screen.queryByTestId("layered-cell-codex-native-desktop")).not.toBeInTheDocument();
    expect(screen.getAllByText("Not on Windows").length).toBeGreaterThan(0);
  });

  it("keeps the agent name visible when it has no advertised permission options", () => {
    render(<Table />);
    expect(screen.getByRole("rowheader", { name: /Devin/ })).toHaveTextContent(
      "No advertised permission options",
    );
    expect(screen.queryByTestId("layered-row-devin-native")).not.toBeInTheDocument();
  });

  it("saves Manual as a real permission value with one patch", async () => {
    render(<Table />);
    fireEvent.click(screen.getByTestId("layered-cell-claude-native-desktop"));
    await choose("Manual");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(readCallingDefaults().desktop["claude-native"]).toEqual({ permission: "default" });
    expect(queuePatch).toHaveBeenCalledTimes(1);
  });

  it.each(["model", "effort", "permission", "speed"] as const)(
    "groups %s rows by host installation rather than whether a default is saved",
    (field) => {
      const macHost: Host = {
        host_id: "mac-host",
        name: "Workstation Mac",
        owner: "local",
        status: "online",
        platform: "darwin",
        configured_harnesses: {
          "claude-native": true,
          "claude-sdk": true,
          "antigravity-native": true,
          "ag-acp": true,
          copilot: true,
          "devin-native": "binary-missing",
        },
      };
      const winHost: Host = {
        host_id: "win-host",
        name: "Workstation Win",
        owner: "local",
        status: "online",
        platform: "win32",
        configured_harnesses: {
          "claude-sdk": true,
          copilot: false,
          "ag-acp": false,
          "devin-native": false,
        },
      };
      render(
        <AgentDefaultsTable
          hosts={[winHost, macHost]}
          master={{ "mac-host": { "claude-native": { model: "claude-opus" } } }}
          field={field}
          catalogs={[]}
          harnesses={[
            "claude-native",
            "claude-sdk",
            "antigravity-native",
            "ag-acp",
            "copilot",
            "devin-native",
          ]}
          names={{
            "claude-native": "Claude Code",
            "claude-sdk": "Claude SDK",
            "antigravity-native": "AG",
            "ag-acp": "AG ACP",
            copilot: "Copilot",
            "devin-native": "Devin",
          }}
          foldUnavailable
          onChange={vi.fn()}
        />,
      );

      // Installed on >=1 host with no explicit default -> stays in main table.
      expect(screen.getByText("Claude Code")).toBeVisible();
      expect(screen.getByText("Claude SDK")).toBeVisible();
      expect(screen.getByText("AG")).toBeVisible();
      expect(screen.getByText("AG ACP")).toBeVisible();
      expect(screen.getByText("Copilot")).toBeVisible();

      // Installed nowhere -> folded under "Not installed (1)".
      expect(screen.queryByText("Devin")).toBeNull();
      const fold = screen.getByRole("button", { name: "Not installed (1)" });
      expect(fold).toHaveAttribute("aria-expanded", "false");

      // Installed on one host only -> main table row keeps the other host's unavailable text.
      const agRow = screen.getByText("AG").closest("tr")!;
      expect(within(agRow).getByText("Not on Windows")).toBeVisible();
      const copilotRow = screen.getByText("Copilot").closest("tr")!;
      expect(within(copilotRow).getByText("Not installed here")).toBeVisible();

      if (field === "model") {
        // Installed with no explicit default renders the muted harness default without a pink dot.
        const agMacCell = screen.getByTestId("layered-cell-antigravity-native-mac-host");
        expect(agMacCell).toHaveTextContent("Agent's default");
        expect(agMacCell.querySelector(".bg-pink-500")).toBeNull();
      }

      // Expanding reveals the uninstalled agent with unavailable cells on every host.
      fireEvent.click(fold);
      expect(fold).toHaveAttribute("aria-expanded", "true");
      const devinRow = screen.getByText("Devin").closest("tr")!;
      expect(within(devinRow).getByText("Not on Windows")).toBeVisible();
      expect(within(devinRow).getByText("Not installed here")).toBeVisible();
    },
  );

  it("keeps a one-host installed agent in the main table on mobile even when viewing the other host", () => {
    const macHost: Host = {
      host_id: "mac-host",
      name: "Workstation Mac",
      owner: "local",
      status: "online",
      platform: "darwin",
      configured_harnesses: { "ag-acp": true, "devin-native": false },
    };
    const winHost: Host = {
      host_id: "win-host",
      name: "Workstation Win",
      owner: "local",
      status: "online",
      platform: "win32",
      configured_harnesses: { "ag-acp": false, "devin-native": false },
    };
    render(
      <AgentDefaultsTable
        hosts={[winHost, macHost]}
        visibleHostId="win-host"
        master={{}}
        field="model"
        catalogs={[]}
        harnesses={["ag-acp", "devin-native"]}
        names={{ "ag-acp": "AG ACP", "devin-native": "Devin" }}
        foldUnavailable
        onChange={vi.fn()}
      />,
    );
    const agAcpRow = screen.getByText("AG ACP").closest("tr")!;
    expect(within(agAcpRow).getByText("Not installed here")).toBeVisible();
    expect(screen.queryByText("Devin")).toBeNull();
    expect(screen.getByRole("button", { name: "Not installed (1)" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });

  it("folds bare acp and needs-auth in-process SDK harnesses even when acp aggregate flag is true", () => {
    const macHost: Host = {
      host_id: "mac-host",
      name: "Workstation Mac",
      owner: "local",
      status: "online",
      platform: "darwin",
      configured_harnesses: {
        "claude-native": true,
        acp: true,
        "openai-agents": "needs-auth",
      },
    };
    render(
      <AgentDefaultsTable
        hosts={[macHost]}
        master={{}}
        field="model"
        catalogs={[]}
        capabilities={{
          "claude-native": { integration_mode: "native-tui" },
          acp: { integration_mode: "acp-subprocess" },
          "openai-agents": { integration_mode: "sdk-in-process" },
        }}
        harnesses={["claude-native", "acp", "openai-agents"]}
        names={{ "claude-native": "Claude Code", acp: "ACP", "openai-agents": "OpenAI Agents" }}
        foldUnavailable
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByText("Claude Code")).toBeVisible();
    expect(screen.queryByText("ACP")).toBeNull();
    expect(screen.queryByText("OpenAI Agents")).toBeNull();
    const fold = screen.getByRole("button", { name: "Not installed (2)" });
    fireEvent.click(fold);
    expect(screen.getByTestId("layered-row-acp")).toBeVisible();
    expect(screen.getByTestId("layered-row-openai-agents")).toBeVisible();
  });

  it("shows a host-config unmapped hint for custom ACP modes without permission_concepts", () => {
    const customHost: Host = {
      host_id: "mac-host",
      name: "Workstation Mac",
      owner: "local",
      status: "online",
      platform: "darwin",
      configured_harnesses: { "acp:opencode": true },
    };
    render(
      <AgentDefaultsTable
        hosts={[customHost]}
        master={{ "*": { "acp:opencode": { permission: "raw-mode" } } }}
        field="permission"
        catalogs={[
          {
            host_id: "mac-host",
            harness: "acp:opencode",
            models: [],
            permission_options: [{ value: "raw-mode", label: "raw-mode" }],
            fetched_at: null,
            stale: false,
            error: null,
          },
        ]}
        harnesses={["acp:opencode"]}
        names={{ "acp:opencode": "OpenCode" }}
        onChange={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("layered-row-acp:opencode"));
    expect(
      screen.getByText(
        "Sets the agent's own mode. Unmapped in host config; excluded from shared permission defaults.",
      ),
    ).toBeVisible();
  });
  it("shows model edit icon and customised mark on Model tab even before ACP rules exist", () => {
    const onEditModels = vi.fn();
    render(
      <AgentDefaultsTable
        hosts={[
          {
            host_id: "host-a",
            name: "Alpha",
            owner: "local",
            status: "online",
            platform: "darwin",
            configured_harnesses: {
              "antigravity-native": true,
              "acp:hermes-fn": true,
            },
          },
        ]}
        master={{}}
        field="model"
        catalogs={[]}
        capabilities={{
          "antigravity-native": {
            label: "AG",
            integration_mode: "native-tui",
            calling_defaults: { model_options: true, inherits_from: null },
          },
          "acp:hermes-fn": {
            label: "ACP · hermes-fn",
            integration_mode: "acp-subprocess",
            calling_defaults: { model_options: true, inherits_from: null },
          },
        }}
        harnesses={["antigravity-native", "acp:hermes-fn"]}
        agentControls={{
          version: 1,
          unreadable: false,
          warnings: [],
          document: { version: 1 },
          tiers: {},
          agents: {
            "antigravity-native": {
              harness: "antigravity-native",
              customized: false,
              supports_composite: true,
              composite_relabel_only: false,
              known_modes: [],
              entries: [],
              model_map: { "claude-opus": "claude-opus-5-5-high" },
              model_customized: true,
            },
          },
        }}
        onEditAgentModels={onEditModels}
        onChange={vi.fn()}
      />,
    );

    expect(screen.getByTestId("agent-models-customised-antigravity-native")).toBeVisible();
    expect(screen.queryByTestId("agent-permissions-customised-antigravity-native")).toBeNull();

    fireEvent.click(screen.getByTestId("edit-agent-models-antigravity-native"));
    expect(onEditModels).toHaveBeenCalledWith("antigravity-native");

    // ACP row without prior document entry still shows its edit button on Model tab.
    fireEvent.click(screen.getByTestId("edit-agent-models-acp:hermes-fn"));
    expect(onEditModels).toHaveBeenCalledWith("acp:hermes-fn");
  });
});
