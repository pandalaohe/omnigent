import { beforeEach, describe, expect, it, vi } from "vitest";

const { resolveCallingDefaultsMock, listCatalogsMock } = vi.hoisted(() => ({
  resolveCallingDefaultsMock: vi.fn(),
  listCatalogsMock: vi.fn(),
}));

vi.mock("./callingDefaultsApi", () => ({
  resolveCallingDefaults: resolveCallingDefaultsMock,
  listCallingDefaultCatalogs: listCatalogsMock,
}));

import { resolveCallingSeed } from "./callingDefaultsSeed";
import type { AgentControlsSnapshot } from "./agentControlsApi";

describe("calling-defaults model mapping seed", () => {
  beforeEach(() => {
    resolveCallingDefaultsMock.mockReset();
    listCatalogsMock.mockReset();
    listCatalogsMock.mockResolvedValue([]);
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_codex",
      harness: "codex",
      model: "resolved/b",
      effort: null,
      speed: null,
      permission: null,
      sources: { agent: "master", model: "master", effort: "none" },
      problems: [],
      notes: [
        {
          setting: "master",
          saved: "requested/a",
          model: "resolved/b",
          outcome: "mapped",
          host: "host-a",
        },
      ],
    });
  });

  it("keeps the requested id through preview so create does not apply a chained rule", async () => {
    const seed = await resolveCallingSeed({
      projectId: "",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_codex", model: "", effort: "" },
      touched: { agent: false, model: false, effort: false },
      preserveAgent: true,
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });

    // NewChatDialog submits seed.model as model_override. The server maps that
    // original selection once to resolved/b, never onward to a B -> C rule.
    expect(seed.model).toBe("requested/a");
    expect(seed.model).not.toBe("resolved/b");
    expect(resolveCallingDefaultsMock).toHaveBeenCalledTimes(1);
  });

  it("checks speed and carried effort against mapped target B while submitting requested A", async () => {
    listCatalogsMock.mockResolvedValue([
      {
        host_id: "host-a",
        harness: "codex",
        fetched_at: 10,
        error: null,
        stale: false,
        models: [
          { id: "requested/a", model: "requested/a" },
          {
            id: "resolved/b",
            model: "resolved/b",
            serviceTiers: [{ id: "priority", name: "Fast" }],
            supportedReasoningEfforts: [{ reasoningEffort: "xhigh" }],
          },
        ],
      },
    ]);
    const agentControls = {
      version: 1,
      unreadable: false,
      warnings: [],
      document: { version: 1 },
      tiers: {},
      agents: {
        codex: {
          harness: "codex",
          customized: false,
          supports_composite: false,
          composite_relabel_only: false,
          known_modes: [],
          entries: [],
          model_map: { "requested/a": "resolved/b" },
        },
      },
    } as AgentControlsSnapshot;

    const seed = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_codex", model: "", effort: "", speed: "" },
      touched: { agent: false, model: false, effort: false, speed: false },
      carryEnabled: true,
      carry: {
        last_agent_id: "ag_codex",
        agents: {
          ag_codex: {
            harness: "codex",
            model: "requested/a",
            effort: "xhigh",
            speed: "fast",
            at: 100,
          },
        },
      },
      agentControls,
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });

    expect(seed.model).toBe("requested/a");
    expect(seed.effort).toBe("xhigh");
    expect(seed.speed).toBe("fast");
  });

  it("resolves the concrete catalog Default through model_map for effort and speed while keeping Default", async () => {
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_codex",
      harness: "codex",
      model: null,
      effort: null,
      speed: null,
      permission: null,
      sources: { agent: "master", model: "none", effort: "none" },
      problems: [],
      notes: [],
    });
    listCatalogsMock.mockResolvedValue([
      {
        host_id: "host-a",
        harness: "codex",
        fetched_at: 10,
        error: null,
        stale: false,
        models: [
          {
            id: "default/a",
            model: "default/a",
            isDefault: true,
            supportedReasoningEfforts: [{ reasoningEffort: "medium" }],
          },
          {
            id: "mapped/b",
            model: "mapped/b",
            serviceTiers: [{ id: "priority", name: "Fast" }],
            supportedReasoningEfforts: [{ reasoningEffort: "xhigh" }],
          },
        ],
      },
    ]);
    const agentControls = {
      version: 1,
      unreadable: false,
      warnings: [],
      document: { version: 1 },
      tiers: {},
      agents: {
        codex: {
          harness: "codex",
          customized: false,
          supports_composite: false,
          composite_relabel_only: false,
          known_modes: [],
          entries: [],
          model_map: { "default/a": "mapped/b" },
        },
      },
    } as AgentControlsSnapshot;

    const seed = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_codex", model: "", effort: "", speed: "" },
      touched: { agent: false, model: false, effort: false, speed: false },
      carryEnabled: true,
      carry: {
        last_agent_id: "ag_codex",
        agents: {
          ag_codex: {
            harness: "codex",
            model: "",
            effort: "xhigh",
            speed: "fast",
            at: 100,
          },
        },
      },
      agentControls,
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });

    expect(seed.model).toBeNull();
    expect(seed.effort).toBe("xhigh");
    expect(seed.speed).toBe("fast");
  });
});
