import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AgentModelEditorSheet } from "@/components/AgentModelEditorSheet";
import type { Host } from "@/hooks/useHosts";
import type { AgentControlsAgent, AgentControlsDocument } from "@/lib/agentControlsApi";
import type { CallingDefaultsCatalogRow } from "@/lib/callingDefaultsApi";

const mobileState = vi.hoisted(() => ({ isMobile: false }));

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => mobileState.isMobile,
}));

afterEach(() => {
  cleanup();
  mobileState.isMobile = false;
});

const HOSTS: Host[] = [
  {
    host_id: "host-a",
    name: "Alpha",
    owner: "local",
    status: "online",
    platform: "darwin",
    configured_harnesses: { "antigravity-native": true },
  },
  {
    host_id: "host-b",
    name: "Beta",
    owner: "local",
    status: "online",
    platform: "win32",
    configured_harnesses: { "antigravity-native": true },
  },
];

const CATALOGS: CallingDefaultsCatalogRow[] = [
  {
    host_id: "host-a",
    harness: "antigravity-native",
    fetched_at: 1700000000,
    error: null,
    stale: false,
    models: [
      { id: "gemini-4-neon-high", model: "gemini-4-neon-high", displayName: "Gemini 4 Neon High" },
      { id: "claude-opus-5-5-high", model: "claude-opus-5-5-high", displayName: "Claude Opus 5.5" },
    ],
  },
  {
    host_id: "host-b",
    harness: "antigravity-native",
    fetched_at: 1700000000,
    error: null,
    stale: false,
    models: [
      { id: "gpt-oss-120b-medium", model: "gpt-oss-120b-medium", displayName: "GPT OSS 120B" },
    ],
  },
];

const SAMPLE_AGENT: AgentControlsAgent = {
  harness: "antigravity-native",
  customized: false,
  supports_composite: true,
  composite_relabel_only: false,
  known_modes: [],
  entries: [],
  model_map: {
    "claude-opus": "custom-unlisted-model",
    "broken-alias": "bad-target",
  },
  model_customized: true,
  model_failures: {
    "broken-alias": {
      host: "host-a",
      date: "2026-12-02",
      message: "Invalid model selection",
    },
  },
};

describe("AgentModelEditorSheet", () => {
  it("renders title, intro note, unverified mark, and inline failure without dropping the row", () => {
    const doc: AgentControlsDocument = {
      version: 1,
      agents: {
        "antigravity-native": {
          model: {
            map: {
              "claude-opus": "custom-unlisted-model",
              "broken-alias": "bad-target",
            },
          },
        },
      },
      failures: {
        "antigravity-native": {
          "model:broken-alias": {
            host: "host-a",
            date: "2026-12-02",
            message: "Invalid model selection",
          },
        },
      },
    };

    render(
      <AgentModelEditorSheet
        open
        onOpenChange={() => {}}
        harness="antigravity-native"
        agentName="Antigravity"
        agent={SAMPLE_AGENT}
        document={doc}
        hosts={HOSTS}
        catalogs={CATALOGS}
        onSaveDocument={async () => {}}
      />,
    );

    expect(screen.getByText("Antigravity · model names")).toBeInTheDocument();
    expect(
      screen.getByText(
        /Changes apply when creating new sessions\. Existing sessions keep their current model\./,
      ),
    ).toBeInTheDocument();
    expect(screen.getAllByText("Unverified").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByTestId("agent-model-row-broken-alias")).toBeInTheDocument();
    expect(screen.getByTestId("agent-model-failure-broken-alias")).toHaveTextContent(
      "Failed on host-a, 2026-12-02 · Invalid model selection",
    );
  });

  it("adds a new mapping rule, syncs selected host models, resets row, and resets agent", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn().mockResolvedValue(undefined);
    const onSync = vi.fn().mockResolvedValue([{ ...CATALOGS[0]!, fetched_at: 1700000001 }]);

    const { rerender } = render(
      <AgentModelEditorSheet
        open
        onOpenChange={() => {}}
        harness="antigravity-native"
        agentName="Antigravity"
        agent={{ ...SAMPLE_AGENT, model_map: {}, model_customized: false, model_failures: {} }}
        document={{ version: 1 }}
        hosts={HOSTS}
        catalogs={CATALOGS}
        onSyncModels={onSync}
        onSaveDocument={onSave}
      />,
    );

    await user.click(screen.getByTestId("agent-model-sync-button"));
    await waitFor(() => expect(onSync).toHaveBeenCalledWith("host-a", "antigravity-native"));
    expect(screen.getByText("Model list updated")).toBeInTheDocument();

    const requestedInput = screen.getByLabelText("When asked for");
    const targetInput = screen.getByRole("combobox", { name: "Send" });
    await user.type(requestedInput, "claude-opus");
    await user.type(targetInput, "custom-unlisted");
    expect(screen.getByTestId("agent-model-add-rule")).toBeDisabled();
    await user.clear(targetInput);
    await user.type(targetInput, "gemini-4-neon-high");
    await user.click(await screen.findByRole("option", { name: /gemini-4-neon-high/ }));
    await user.click(screen.getByTestId("agent-model-add-rule"));

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0]![0]).toEqual({
      version: 1,
      agents: {
        "antigravity-native": {
          model: { map: { "claude-opus": "gemini-4-neon-high" } },
        },
      },
    });

    // Reject invalid model name client-side without saving.
    await user.clear(requestedInput);
    await user.type(requestedInput, "-bad-flag");
    await user.type(targetInput, "gemini-4-neon-high");
    await user.click(await screen.findByRole("option", { name: /gemini-4-neon-high/ }));
    await user.click(screen.getByTestId("agent-model-add-rule"));
    expect(screen.getByRole("alert")).toHaveTextContent(/valid model id/i);
    expect(onSave).toHaveBeenCalledTimes(1);

    // Rerender with saved rule and reset this agent.
    rerender(
      <AgentModelEditorSheet
        open
        onOpenChange={() => {}}
        harness="antigravity-native"
        agentName="Antigravity"
        agent={{
          ...SAMPLE_AGENT,
          model_map: { "claude-opus": "custom-unlisted" },
          model_customized: true,
          model_failures: {},
        }}
        document={{
          version: 1,
          agents: {
            "antigravity-native": {
              model: { map: { "claude-opus": "custom-unlisted" } },
              permission: { hidden: ["plan"] },
            },
          },
        }}
        hosts={HOSTS}
        catalogs={CATALOGS}
        onSyncModels={onSync}
        onSaveDocument={onSave}
      />,
    );

    await user.click(screen.getByTestId("agent-model-reset-agent"));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(2));
    expect(onSave.mock.calls[1]![0]).toEqual({
      version: 1,
      agents: {
        "antigravity-native": {
          permission: { hidden: ["plan"] },
        },
      },
    });
  });

  it("disables Sync offline and does not report a cached row as refreshed", async () => {
    const user = userEvent.setup();
    const onSync = vi.fn().mockResolvedValue(CATALOGS);
    const baseProps = {
      open: true,
      onOpenChange: () => {},
      harness: "antigravity-native",
      agentName: "Antigravity",
      agent: { ...SAMPLE_AGENT, model_map: {}, model_customized: false, model_failures: {} },
      document: { version: 1 } as AgentControlsDocument,
      catalogs: CATALOGS,
      onSyncModels: onSync,
      onSaveDocument: async () => {},
    };
    const { rerender } = render(<AgentModelEditorSheet {...baseProps} hosts={HOSTS} />);

    await user.click(screen.getByTestId("agent-model-sync-button"));
    expect(
      await screen.findByText("Model list was not updated for this host and agent."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Model list updated")).not.toBeInTheDocument();

    rerender(
      <AgentModelEditorSheet
        {...baseProps}
        hosts={[{ ...HOSTS[0]!, status: "offline" }, HOSTS[1]!]}
      />,
    );
    expect(screen.getByTestId("agent-model-sync-button")).toBeDisabled();
    rerender(
      <AgentModelEditorSheet
        {...baseProps}
        hosts={[
          {
            ...HOSTS[0]!,
            configured_harnesses: { "antigravity-native": "needs-auth" },
          },
          HOSTS[1]!,
        ]}
      />,
    );
    expect(screen.getByTestId("agent-model-sync-button")).toBeDisabled();
    expect(onSync).toHaveBeenCalledTimes(1);
  });

  it("renders bottom-sheet layout on 390px mobile viewports and resets individual rows", async () => {
    mobileState.isMobile = true;
    const onSave = vi.fn().mockResolvedValue(undefined);
    const doc: AgentControlsDocument = {
      version: 1,
      agents: {
        "antigravity-native": {
          model: {
            map: {
              "claude-opus": "claude-opus-5-5-high",
            },
          },
        },
      },
    };

    render(
      <AgentModelEditorSheet
        open
        onOpenChange={() => {}}
        harness="antigravity-native"
        agentName="Antigravity"
        agent={{
          ...SAMPLE_AGENT,
          model_map: { "claude-opus": "claude-opus-5-5-high" },
          model_failures: {},
        }}
        document={doc}
        hosts={HOSTS}
        catalogs={CATALOGS}
        onSaveDocument={onSave}
      />,
    );

    const sheet = screen.getByTestId("agent-model-editor-sheet");
    expect(sheet.className).toContain("bottom-0");

    fireEvent.click(screen.getByRole("button", { name: "Reset to default: claude-opus" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledWith({ version: 1 }));
  });

  it("keys Sync status to the host and harness that started the refresh", async () => {
    const user = userEvent.setup();
    let finishSync!: (rows: CallingDefaultsCatalogRow[]) => void;
    const pendingSync = new Promise<CallingDefaultsCatalogRow[]>((resolve) => {
      finishSync = resolve;
    });
    const onSync = vi.fn().mockReturnValueOnce(pendingSync);
    render(
      <AgentModelEditorSheet
        open
        onOpenChange={() => {}}
        harness="antigravity-native"
        agentName="Antigravity"
        agent={{ ...SAMPLE_AGENT, model_map: {}, model_customized: false, model_failures: {} }}
        document={{ version: 1 }}
        hosts={HOSTS}
        catalogs={CATALOGS}
        onSyncModels={onSync}
        onSaveDocument={async () => {}}
      />,
    );

    await user.click(screen.getByTestId("agent-model-sync-button"));
    await user.click(screen.getByRole("combobox", { name: "Host model list" }));
    await user.click(await screen.findByText("Beta"));

    finishSync([{ ...CATALOGS[0]!, fetched_at: 1700009999 }, ...CATALOGS.slice(1)]);
    await waitFor(() => expect(onSync).toHaveBeenCalledTimes(1));
    expect(screen.queryByText("Model list updated")).not.toBeInTheDocument();

    await user.click(screen.getByRole("combobox", { name: "Host model list" }));
    await user.click(await screen.findByText("Alpha"));
    expect(await screen.findByText("Model list updated")).toBeInTheDocument();
  });

  it("resets only model rules and model failures without deleting permission settings (H5)", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const doc: AgentControlsDocument = {
      version: 1,
      agents: {
        "antigravity-native": {
          model: {
            map: {
              "claude-opus": "claude-opus-5-5-high",
            },
          },
          permission: {
            entries: {
              custom: { native: { mode: "plan" } },
            },
          },
          allow_terminals: false,
        },
      },
      failures: {
        "antigravity-native": {
          "model:claude-opus": {
            host: "alpha",
            date: "2026-12-01",
            message: "missing",
          },
          custom: {
            host: "alpha",
            date: "2026-12-01",
            message: "perm error",
          },
        },
      },
    };

    render(
      <AgentModelEditorSheet
        open
        onOpenChange={() => {}}
        harness="antigravity-native"
        agentName="Antigravity"
        agent={{
          ...SAMPLE_AGENT,
          model_map: { "claude-opus": "claude-opus-5-5-high" },
          model_customized: true,
          model_failures: {
            "claude-opus": { host: "alpha", date: "2026-12-01", message: "missing" },
          },
        }}
        document={doc}
        hosts={HOSTS}
        catalogs={CATALOGS}
        onSaveDocument={onSave}
      />,
    );

    fireEvent.click(screen.getByTestId("agent-model-reset-agent"));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith({
        version: 1,
        agents: {
          "antigravity-native": {
            permission: {
              entries: {
                custom: { native: { mode: "plan" } },
              },
            },
            allow_terminals: false,
          },
        },
        failures: {
          "antigravity-native": {
            custom: {
              host: "alpha",
              date: "2026-12-01",
              message: "perm error",
            },
          },
        },
      }),
    );
  });
});
