import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ModelEffortFields } from "./ModelEffortFields";
import { useScheduledHarnessSettings } from "./useScheduledHarnessSettings";
import { testAgent } from "@/test/agentFixtures";
import { AGENT_CONTROLS_QUERY_KEY } from "@/lib/agentControlsApi";
import type * as AgentLabels from "@/lib/agentLabels";
import type { NativeModelOption } from "@/lib/types";

const { hostCatalog } = vi.hoisted(() => ({
  hostCatalog: vi.fn<() => NativeModelOption[] | undefined>(),
}));
vi.mock("@/hooks/useHosts", () => ({ useHostModelOptions: () => ({ data: hostCatalog() }) }));
vi.mock("@/hooks/useSandboxModelOptions", () => ({
  useSandboxModelOptions: () => ({ data: undefined }),
  previewIsUnsupported: () => false,
}));
vi.mock("@/lib/agentControlsApi", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useAgentControls: vi.fn(() => ({ data: undefined, isLoading: false, isError: false })),
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabels>()),
  useHarnessCapabilities: () => ({
    pi: { calling_defaults: { model_options: true, inherits_from: "pi-native" } },
  }),
}));
afterEach(() => {
  cleanup();
  hostCatalog.mockReset();
});

function Fields({ harness }: { harness: string }) {
  const settings = useScheduledHarnessSettings(
    testAgent("agent", "fixture", { harness }),
    undefined,
    false,
    "saved-model",
    true,
  );
  return (
    <ModelEffortFields
      model="saved-model"
      effort="saved-effort"
      permissionMode=""
      speed=""
      settings={settings}
      onModelChange={vi.fn()}
      onEffortChange={vi.fn()}
      onPermissionModeChange={vi.fn()}
      onSpeedChange={vi.fn()}
    />
  );
}

function renderFields(harness: string) {
  const client = new QueryClient();
  client.setQueryData(AGENT_CONTROLS_QUERY_KEY, null);
  render(
    <QueryClientProvider client={client}>
      <Fields harness={harness} />
    </QueryClientProvider>,
  );
  fireEvent.keyDown(screen.getByTestId("task-model-trigger"), { key: "Enter" });
}

it.each(["pi-native", "pi", "acp:neutral", "devin-native"])(
  "does not offer Claude aliases for %s without its catalog",
  async (harness) => {
    renderFields(harness);
    expect(await screen.findByRole("option", { name: "saved-model" })).toBeInTheDocument();
    expect(screen.getAllByRole("option")).toHaveLength(2);
    expect(screen.queryByRole("option", { name: "Opus" })).not.toBeInTheDocument();
  },
);

it("offers ordinary catalog models and omits Fusion configurations", async () => {
  hostCatalog.mockReturnValue([
    { id: "plain", displayName: "Plain" },
    { id: "fusion", displayName: "Fusion", fusion: { combos: [], default: "" } },
  ]);
  renderFields("devin-native");
  expect(await screen.findByRole("option", { name: "Plain" })).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: "Fusion" })).not.toBeInTheDocument();
});
