import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { AgentPermissionEditorSheet } from "@/components/AgentPermissionEditorSheet";
import { CompositeTiersEditorSheet } from "@/components/CompositeTiersEditorSheet";
import { effectivePermissionOptions, type AgentControlsSnapshot } from "@/lib/agentControlsApi";

const SAMPLE_SNAPSHOT: AgentControlsSnapshot = {
  version: 1,
  unreadable: false,
  warnings: [],
  document: { version: 1 },
  tiers: {
    "omni-auto": {
      id: "omni-auto",
      label: "Omni auto",
      answerer: "rules",
      agents: "all",
      builtin: true,
      supported_agents: ["antigravity-native", "pi", "pi-native"],
    },
  },
  agents: {
    "antigravity-native": {
      harness: "antigravity-native",
      customized: false,
      supports_composite: true,
      composite_relabel_only: false,
      known_modes: [
        { value: "default", label: "Ask every time" },
        { value: "plan", label: "Plan" },
        { value: "accept-edits", label: "Accept edits" },
        { value: "auto", label: "Auto" },
        { value: "full", label: "Full access" },
      ],
      entries: [
        {
          id: "ask",
          label: "Ask every time",
          description: "Ask before each tool call",
          concept: "manual",
          contexts: ["create", "default"],
          mode: "default",
          launch_args: null,
          base: null,
          answerer: "user",
          live_switch: true,
          source: "builtin",
          hidden: false,
          stance: "manual",
          marks: [],
          default_mode: "default",
          default_launch_args: [],
          recipe_digest: null,
          failure: null,
        },
        {
          id: "accept-edits",
          label: "Accept edits",
          description: "Approve workspace edits",
          concept: "edit-automatic",
          contexts: ["create", "default"],
          mode: "accept-edits",
          launch_args: null,
          base: null,
          answerer: "user",
          live_switch: true,
          source: "builtin",
          hidden: false,
          stance: "edit-automatic",
          marks: [],
          default_mode: "accept-edits",
          default_launch_args: ["--mode", "accept-edits"],
          recipe_digest: null,
          failure: null,
        },
        {
          id: "auto",
          label: "Auto",
          description: "Official Auto",
          concept: "automatic",
          contexts: ["create", "default"],
          mode: "auto",
          launch_args: null,
          base: null,
          answerer: "user",
          live_switch: true,
          source: "builtin",
          hidden: false,
          stance: "automatic",
          marks: [],
          default_mode: "auto",
          default_launch_args: ["--mode", "auto"],
          recipe_digest: null,
          failure: null,
        },
        {
          id: "omni-auto",
          label: "Omni auto",
          description: "Uses Accept edits with Omnigent severe-risk rules answering prompts",
          concept: "omni-automatic",
          contexts: ["create", "default"],
          mode: "accept-edits",
          launch_args: null,
          base: "accept-edits",
          answerer: "rules",
          live_switch: true,
          source: "composite",
          hidden: false,
          stance: "omni-automatic",
          marks: [],
          default_mode: "accept-edits",
          default_launch_args: ["--mode", "accept-edits"],
          recipe_digest: "abcdef0123456789",
          failure: null,
        },
      ],
    },
    "pi-native": {
      harness: "pi-native",
      customized: false,
      supports_composite: true,
      composite_relabel_only: true,
      known_modes: [{ value: "auto", label: "Omni auto" }],
      entries: [
        {
          id: "auto",
          label: "Omni auto",
          description: "Severe rules floor",
          concept: "omni-automatic",
          contexts: ["create", "default"],
          mode: "auto",
          launch_args: null,
          base: null,
          answerer: "rules",
          live_switch: true,
          source: "builtin",
          hidden: false,
          stance: "omni-automatic",
          marks: [],
          default_mode: "auto",
          default_launch_args: [],
          recipe_digest: null,
          failure: null,
        },
      ],
    },
    "claude-native": {
      harness: "claude-native",
      customized: false,
      supports_composite: false,
      composite_relabel_only: false,
      known_modes: [{ value: "auto", label: "Auto" }],
      entries: [
        {
          id: "auto",
          label: "Auto",
          description: "Official Auto",
          concept: "automatic",
          contexts: ["create", "default"],
          mode: "auto",
          launch_args: null,
          base: null,
          answerer: "user",
          live_switch: true,
          source: "builtin",
          hidden: false,
          stance: "automatic",
          marks: [],
          default_mode: "auto",
          default_launch_args: ["--permission-mode", "auto"],
          recipe_digest: null,
          failure: null,
        },
      ],
    },
  },
};

describe("effectivePermissionOptions", () => {
  it("shows Auto and Omni auto on AG, Omni auto only on Pi, and Auto only on Claude", () => {
    const ag = effectivePermissionOptions("antigravity-native", SAMPLE_SNAPSHOT, []);
    expect(ag.map((o) => [o.value, o.label])).toContainEqual(["auto", "Auto"]);
    expect(ag.map((o) => [o.value, o.label])).toContainEqual(["omni-auto", "Omni auto"]);

    const pi = effectivePermissionOptions("pi-native", SAMPLE_SNAPSHOT, []);
    expect(pi.map((o) => [o.value, o.label])).toEqual([["auto", "Omni auto"]]);

    const claude = effectivePermissionOptions("claude-native", SAMPLE_SNAPSHOT, []);
    expect(claude.map((o) => [o.value, o.label])).toEqual([["auto", "Auto"]]);
  });
});

describe("AgentPermissionEditorSheet", () => {
  it("renders entries, marks, and saves show toggle changes", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn().mockResolvedValue(undefined);
    const agentWithMarks = {
      ...SAMPLE_SNAPSHOT.agents["antigravity-native"]!,
      customized: true,
      entries: [
        {
          ...SAMPLE_SNAPSHOT.agents["antigravity-native"]!.entries[2]!,
          source: "custom" as const,
          mode: "custom-mode",
          live_switch: false,
          marks: ["unverified", "start_only", "failed"],
          failure: { host: "host-a", date: "2026-11-29", message: "bad mode" },
        },
        SAMPLE_SNAPSHOT.agents["antigravity-native"]!.entries[3]!,
      ],
    };

    render(
      <AgentPermissionEditorSheet
        open
        onOpenChange={() => {}}
        harness="antigravity-native"
        agentName="Antigravity"
        agent={agentWithMarks}
        document={{ version: 1 }}
        onSaveDocument={onSave}
      />,
    );

    expect(screen.getByText("Antigravity · permission tiers")).toBeInTheDocument();
    expect(screen.getByText("Unverified")).toBeInTheDocument();
    expect(screen.getByText("Start only")).toBeInTheDocument();
    expect(screen.getByText("Failed on host-a, 2026-11-29")).toBeInTheDocument();
    expect(screen.getByText("Omni auto")).toBeInTheDocument();

    const toggle = screen.getByRole("switch", { name: "Show in pickers: Omni auto" });
    await user.click(toggle);
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0]![0]).toMatchObject({
      version: 1,
      agents: { "antigravity-native": { permission: { hidden: ["omni-auto"] } } },
    });
  });

  it("persists a custom typed mode via editable combobox for agents with more than 5 modes", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn().mockResolvedValue(undefined);
    const claudeSixModes = {
      ...SAMPLE_SNAPSHOT.agents["claude-native"]!,
      known_modes: [
        { value: "default", label: "Default" },
        { value: "acceptEdits", label: "Accept edits" },
        { value: "plan", label: "Plan" },
        { value: "dontAsk", label: "Don't ask" },
        { value: "auto", label: "Auto" },
        { value: "bypassPermissions", label: "Bypass permissions" },
      ],
    };

    render(
      <AgentPermissionEditorSheet
        open
        onOpenChange={() => {}}
        harness="claude-native"
        agentName="Claude Code"
        agent={claudeSixModes}
        document={{ version: 1 }}
        onSaveDocument={onSave}
      />,
    );

    const combobox = screen.getByRole("combobox", { name: "Agent setting: Auto" });
    await user.clear(combobox);
    await user.type(combobox, "my-custom-auto{Enter}");
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0]![0]).toMatchObject({
      version: 1,
      agents: {
        "claude-native": {
          permission: { entries: { auto: { native: { mode: "my-custom-auto" } } } },
        },
      },
    });
  });
});

describe("AgentPermissionEditorSheet official rules", () => {
  it("shows the pass-through fields only for agents that have them, keeping saved text", () => {
    const claude = {
      ...SAMPLE_SNAPSHOT.agents["claude-native"]!,
      official_rules: "claude_auto_mode" as const,
    };
    const { unmount } = render(
      <AgentPermissionEditorSheet
        open
        onOpenChange={() => {}}
        harness="claude-native"
        agentName="Claude Code"
        agent={claude}
        document={{
          version: 1,
          agents: {
            "claude-native": {
              official: { auto_mode: { soft_deny: ["Never run migrations on prod-db"] } },
            },
          },
        }}
        onSaveDocument={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    expect(screen.getByTestId("agent-official-rules")).toBeInTheDocument();
    expect(screen.getByLabelText("Block unless asked")).toHaveValue(
      "Never run migrations on prod-db",
    );
    unmount();

    render(
      <AgentPermissionEditorSheet
        open
        onOpenChange={() => {}}
        harness="antigravity-native"
        agentName="Antigravity"
        agent={{ ...SAMPLE_SNAPSHOT.agents["antigravity-native"]!, official_rules: null }}
        document={{ version: 1 }}
        onSaveDocument={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    expect(screen.queryByTestId("agent-official-rules")).toBeNull();
  });
});

describe("CompositeTiersEditorSheet", () => {
  it("renders built-in Omni auto and adds a custom composite tier", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(
      <CompositeTiersEditorSheet
        open
        onOpenChange={() => {}}
        tiers={SAMPLE_SNAPSHOT.tiers}
        document={{ version: 1 }}
        onSaveDocument={onSave}
      />,
    );

    expect(screen.getByText("Composite permission tiers")).toBeInTheDocument();
    const input = screen.getByLabelText("Add tier");
    await user.type(input, "Safe Auto");
    await user.click(screen.getByTestId("composite-tiers-add-button"));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0]![0]).toMatchObject({
      version: 1,
      tiers: {
        "safe-auto": { label: "Safe Auto", answerer: "rules", agents: "all" },
      },
    });
  });
});
