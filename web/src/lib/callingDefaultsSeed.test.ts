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

  it("keeps unmapped Default capabilities when server does not map host Default (Medium 5)", async () => {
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
    expect(seed.serverDefaultModel).toBeNull();
    expect(seed.effort).toBeNull();
    expect(seed.speed).toBeNull();
  });

  it("checks mapped target capabilities across provider_aliases for remembered explicit picks", async () => {
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_codex",
      harness: "codex",
      model: "requested/a",
      effort: null,
      speed: null,
      permission: null,
      sources: { agent: "master", model: "master", effort: "none" },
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
            id: "new/b",
            model: "new/b",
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
      provider_aliases: { old: ["new", "old"] },
      agents: {
        codex: {
          harness: "codex",
          customized: false,
          supports_composite: false,
          composite_relabel_only: false,
          known_modes: [],
          entries: [],
          model_map: { "requested/a": "old/b" },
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

  it("uses serverDefaultModel for effort and speed when sources.model is agent_default", async () => {
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_codex",
      harness: "codex",
      model: "mapped/b",
      effort: null,
      speed: null,
      permission: null,
      sources: { agent: "master", model: "agent_default", effort: "none" },
      problems: [],
      notes: [
        {
          setting: "agent_default",
          saved: "agent/a",
          model: "mapped/b",
          outcome: "mapped",
          host: "host-a",
        },
      ],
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
            id: "default/other",
            model: "default/other",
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

    const clearedDefaultSeed = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_codex", model: "", effort: "", speed: "" },
      touched: { agent: false, model: true, effort: false, speed: false },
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
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });

    expect(clearedDefaultSeed.model).toBeNull();
    expect(clearedDefaultSeed.serverDefaultModel).toBe("mapped/b");
    expect(clearedDefaultSeed.effort).toBe("xhigh");
    expect(clearedDefaultSeed.speed).toBe("fast");

    const seededAgentDefault = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_codex", model: "", effort: "", speed: "" },
      touched: { agent: false, model: false, effort: false, speed: false },
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });

    expect(seededAgentDefault.model).toBe("agent/a");
    expect(seededAgentDefault.serverDefaultModel).toBe("mapped/b");
  });

  it("uses resolution.default_model even when project overrides resolution.model and clearing to Default (M4)", async () => {
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_codex",
      harness: "codex",
      model: "default/other",
      default_model: "mapped/b",
      effort: null,
      speed: null,
      permission: null,
      sources: { agent: "project_host", model: "project_host", effort: "none" },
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
            id: "default/other",
            model: "default/other",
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

    const cleared = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_codex", model: "", effort: "", speed: "" },
      touched: { agent: false, model: true, effort: false, speed: false },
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
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });

    expect(cleared.model).toBeNull();
    expect(cleared.serverDefaultModel).toBe("mapped/b");
    expect(cleared.effort).toBe("xhigh");
    expect(cleared.speed).toBe("fast");
  });

  it("keeps unmapped alias equivalents rejected on restored/carry picks when model_map is empty", async () => {
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_codex",
      harness: "codex",
      model: "new/model",
      effort: null,
      speed: null,
      permission: null,
      sources: { agent: "calling_defaults", model: "calling_defaults", effort: "none" },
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
        models: [{ id: "new/model", model: "new/model", displayName: "New Model" }],
      },
    ]);

    const seeded = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_codex", model: "", effort: "" },
      touched: { agent: false, model: false, effort: false },
      carryEnabled: true,
      carry: {
        last_agent_id: "ag_codex",
        agents: {
          ag_codex: { harness: "codex", model: "old/model", effort: "", at: 100 },
        },
      },
      agentControls: {
        version: 1,
        unreadable: false,
        warnings: [],
        document: { version: 1 },
        tiers: {},
        provider_aliases: { old: ["new", "old"] },
        agents: {
          codex: {
            harness: "codex",
            customized: false,
            supports_composite: false,
            composite_relabel_only: false,
            known_modes: [],
            entries: [],
            model_map: {},
          },
        },
      },
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });

    expect(seeded.model).toBe("new/model");
  });

  it("keeps saved requested model A when server resolve returns B with an unverified or missing note (H3)", async () => {
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_codex",
      harness: "codex",
      model: "mapped/b",
      effort: null,
      speed: null,
      permission: null,
      sources: { agent: "calling_defaults", model: "calling_defaults", effort: "none" },
      problems: [
        {
          field: "model",
          setting: "master",
          message: 'Model "mapped/b" (from mapping saved/a → mapped/b) is not offered.',
        },
      ],
      notes: [
        {
          setting: "master",
          saved: "saved/a",
          model: "mapped/b",
          outcome: "unverified",
          host: "host-a",
        },
      ],
    });
    listCatalogsMock.mockResolvedValue([]);

    const seeded = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: null,
      hostLabel: "Sandbox",
      current: { agentId: "ag_codex", model: "", effort: "" },
      touched: { agent: false, model: false, effort: false },
      carryEnabled: false,
      carry: null,
      agentControls: {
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
            model_map: { "saved/a": "mapped/b" },
          },
        },
      },
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });

    expect(seeded.model).toBe("saved/a");
  });

  it("asks for the managed provider's default on a hostless seed", async () => {
    // S2-mid M4: a hostless (sandbox) target launches on the provider's
    // catalog, so the seed must ask the server to resolve Default there.
    listCatalogsMock.mockResolvedValue([]);
    const seeded = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: null,
      sandboxProvider: "modal",
      hostLabel: "Modal",
      current: { agentId: "ag_codex", model: "", effort: "" },
      touched: { agent: false, model: false, effort: false },
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });
    expect(resolveCallingDefaultsMock).toHaveBeenCalledWith(
      expect.objectContaining({ hostId: null, sandboxProvider: "modal" }),
    );
    expect(seeded.model).toBe("requested/a");
  });

  it("never sends a sandbox provider for a host-bound seed", async () => {
    const seeded = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      sandboxProvider: "modal",
      hostLabel: "box",
      current: { agentId: "ag_codex", model: "", effort: "" },
      touched: { agent: false, model: false, effort: false },
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Codex",
    });
    expect(resolveCallingDefaultsMock).toHaveBeenCalledWith(
      expect.objectContaining({ hostId: "host-a" }),
    );
    expect(resolveCallingDefaultsMock.mock.lastCall?.[0].sandboxProvider ?? null).toBeNull();
    expect(seeded.model).toBe("requested/a");
  });
});
