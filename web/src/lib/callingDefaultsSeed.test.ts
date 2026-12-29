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
import {
  effectiveCatalogModelFor,
  isCatalogModelAvailable,
  type AgentControlsSnapshot,
} from "./agentControlsApi";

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

describe("Pi and AG ACP catalog matching parity", () => {
  const aliasRow = { id: "shared", model: "omnigent/shared", efforts: ["low"] };
  const exactRow = {
    id: "omnigent/shared",
    model: "proxy/omnigent/shared",
    efforts: ["high", "xhigh"],
  };

  const controlsFor = (
    harness: string,
    modelMap: Record<string, string> = {},
    providerAliases?: Record<string, string[]>,
  ): AgentControlsSnapshot => ({
    version: 1,
    unreadable: false,
    warnings: [],
    document: { version: 1 },
    tiers: {},
    ...(providerAliases ? { provider_aliases: providerAliases } : {}),
    agents: {
      [harness]: {
        harness,
        customized: false,
        supports_composite: false,
        composite_relabel_only: false,
        known_modes: [],
        entries: [],
        model_map: modelMap,
      },
    },
  });

  beforeEach(() => {
    resolveCallingDefaultsMock.mockReset();
    listCatalogsMock.mockReset();
  });

  it.each([
    ["pi", "alias-first", [aliasRow, exactRow]],
    ["pi", "exact-first", [exactRow, aliasRow]],
    ["pi-native", "alias-first", [aliasRow, exactRow]],
    ["pi-native", "exact-first", [exactRow, aliasRow]],
  ] as const)(
    "keeps exact Pi id precedence for %s (%s) across touched, carried, default, and mapped seeds",
    async (harness, _order, models) => {
      expect(effectiveCatalogModelFor(models, null, harness, "omnigent/shared")).toBe(
        "omnigent/shared",
      );
      expect(isCatalogModelAvailable(models, null, harness, "omnigent/shared")).toBe(true);
      expect(effectiveCatalogModelFor(models, null, harness, "shared")).toBe("shared");
      expect(isCatalogModelAvailable(models, null, harness, "shared")).toBe(true);

      listCatalogsMock.mockResolvedValue([
        { host_id: "host-a", harness, fetched_at: 10, error: null, stale: false, models },
      ]);
      resolveCallingDefaultsMock.mockResolvedValue({
        agent_id: "ag_pi",
        harness,
        model: "omnigent/shared",
        default_model: "omnigent/shared",
        effort: "low",
        speed: null,
        permission: null,
        sources: { agent: "master", model: "master", effort: "master" },
        problems: [],
        notes: [],
      });

      const touchedSeed = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "omnigent/shared", effort: "high" },
        touched: { agent: false, model: true, effort: true },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(touchedSeed.model).toBe("omnigent/shared");
      expect(touchedSeed.effort).toBe("high");
      expect(touchedSeed.notices).toEqual([]);

      const carriedSeed = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "", effort: "" },
        touched: { agent: false, model: false, effort: false },
        carryEnabled: true,
        carry: {
          last_agent_id: "ag_pi",
          agents: {
            ag_pi: { harness, model: "omnigent/shared", effort: "high", at: 100 },
          },
        },
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(carriedSeed.model).toBe("omnigent/shared");
      expect(carriedSeed.effort).toBe("high");

      const clearedDefault = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "", effort: "" },
        touched: { agent: false, model: true, effort: false },
        carryEnabled: true,
        carry: {
          last_agent_id: "ag_pi",
          agents: { ag_pi: { harness, model: "", effort: "high", at: 100 } },
        },
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(clearedDefault.model).toBeNull();
      expect(clearedDefault.effort).toBe("high");

      const mapped = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "", effort: "" },
        touched: { agent: false, model: false, effort: false },
        carryEnabled: true,
        carry: {
          last_agent_id: "ag_pi",
          agents: { ag_pi: { harness, model: "saved/a", effort: "high", at: 100 } },
        },
        agentControls: controlsFor(harness, { "saved/a": "omnigent/shared" }),
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(mapped.model).toBe("saved/a");
      expect(mapped.effort).toBe("high");
    },
  );

  it.each(["pi", "pi-native"] as const)(
    "handles %s unique bare names and rejects partial nested slashes",
    async (harness) => {
      const uniqueBare = [{ id: "alpha/shared", model: "alpha/shared", efforts: ["low", "high"] }];
      expect(effectiveCatalogModelFor(uniqueBare, null, harness, "shared")).toBe("alpha/shared");
      expect(isCatalogModelAvailable(uniqueBare, null, harness, "shared")).toBe(false);
      expect(
        isCatalogModelAvailable(
          uniqueBare,
          controlsFor(harness, { "saved/a": "shared" }),
          harness,
          "saved/a",
        ),
      ).toBe(false);

      listCatalogsMock.mockResolvedValue([
        {
          host_id: "host-a",
          harness,
          fetched_at: 10,
          error: null,
          stale: false,
          models: uniqueBare,
        },
      ]);
      resolveCallingDefaultsMock.mockResolvedValue({
        agent_id: "ag_pi",
        harness,
        model: "alpha/shared",
        effort: "low",
        speed: null,
        permission: null,
        sources: { agent: "master", model: "master", effort: "master" },
        problems: [],
        notes: [],
      });

      const okBare = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "", effort: "" },
        touched: { agent: false, model: false, effort: false },
        carryEnabled: true,
        carry: {
          last_agent_id: "ag_pi",
          agents: { ag_pi: { harness, model: "shared", effort: "high", at: 100 } },
        },
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(okBare.model).toBe("shared");
      expect(okBare.effort).toBe("high");

      const badEffort = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "shared", effort: "xhigh" },
        touched: { agent: false, model: true, effort: true },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(badEffort.model).toBe("shared");
      expect(badEffort.effort).toBe("low");
      expect(badEffort.notices.some((note) => note.includes("xhigh"))).toBe(true);

      const nested = [
        {
          id: "openrouter/anthropic/claude-sonnet",
          model: "openrouter/anthropic/claude-sonnet",
          efforts: ["low", "high"],
        },
      ];
      expect(isCatalogModelAvailable(nested, null, harness, "anthropic/claude-sonnet")).toBe(false);
      expect(effectiveCatalogModelFor(nested, null, harness, "anthropic/claude-sonnet")).toBe(
        "anthropic/claude-sonnet",
      );
      listCatalogsMock.mockResolvedValue([
        { host_id: "host-a", harness, fetched_at: 10, error: null, stale: false, models: nested },
      ]);
      const rejectedNested = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "anthropic/claude-sonnet", effort: "" },
        touched: { agent: false, model: true, effort: false },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(rejectedNested.model).toBe("alpha/shared");
      expect(rejectedNested.notices.some((note) => note.includes("anthropic/claude-sonnet"))).toBe(
        true,
      );
    },
  );

  it("handles Pi gateway, ladder, mapped alias, and synthetic alias cases", async () => {
    const gateway = [
      { id: "claude-sonnet-5-5", model: "omnigent/claude-sonnet-5-5", efforts: ["low", "high"] },
      {
        id: "moonshotai/kimi-k2.6",
        model: "omnigent/moonshotai/kimi-k2.6",
        efforts: ["low", "high"],
      },
    ];
    expect(effectiveCatalogModelFor(gateway, null, "pi", "omnigent/claude-sonnet-5-5")).toBe(
      "claude-sonnet-5-5",
    );
    expect(isCatalogModelAvailable(gateway, null, "pi", "omnigent/claude-sonnet-5-5")).toBe(false);
    expect(
      isCatalogModelAvailable(
        gateway,
        controlsFor("pi", { "saved/a": "omnigent/claude-sonnet-5-5" }),
        "pi",
        "saved/a",
      ),
    ).toBe(false);
    expect(isCatalogModelAvailable(gateway, null, "pi", "claude-sonnet-5-5")).toBe(true);
    expect(effectiveCatalogModelFor(gateway, null, "pi", "omnigent/moonshotai/kimi-k2.6")).toBe(
      "moonshotai/kimi-k2.6",
    );
    expect(isCatalogModelAvailable(gateway, null, "pi", "other/claude-sonnet-5-5")).toBe(false);

    listCatalogsMock.mockResolvedValue([
      {
        host_id: "host-a",
        harness: "pi",
        fetched_at: 10,
        error: null,
        stale: false,
        models: gateway,
      },
    ]);
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_pi",
      harness: "pi",
      model: "claude-sonnet-5-5",
      effort: "low",
      speed: null,
      permission: null,
      sources: { agent: "master", model: "master", effort: "master" },
      problems: [],
      notes: [],
    });
    const hostGwDirect = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_pi", model: "omnigent/claude-sonnet-5-5", effort: "high" },
      touched: { agent: false, model: true, effort: true },
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Pi",
    });
    expect(hostGwDirect.model).toBe("omnigent/claude-sonnet-5-5");
    expect(hostGwDirect.effort).toBe("high");
    expect(hostGwDirect.notices).toEqual([]);
    const hostGwMapped = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_pi", model: "saved/gw", effort: "high" },
      touched: { agent: false, model: true, effort: true },
      carryEnabled: false,
      carry: null,
      agentControls: controlsFor("pi", { "saved/gw": "omnigent/claude-sonnet-5-5" }),
      isAgentUsable: () => true,
      agentLabel: () => "Pi",
    });
    expect(hostGwMapped.model).toBe("saved/gw");
    expect(hostGwMapped.effort).toBe("high");
    expect(hostGwMapped.notices).toEqual([]);

    const s1A = { id: "alpha/shared", model: "shared", efforts: ["high"] };
    const s1B = { id: "beta/shared", model: "shared", efforts: [] };
    for (const rows of [
      [s1A, s1B],
      [s1B, s1A],
    ]) {
      expect(isCatalogModelAvailable(rows, null, "pi", "shared")).toBe(false);
      expect(effectiveCatalogModelFor(rows, null, "pi", "shared")).toBe("shared");
    }
    const s2 = [{ id: "alpha/beta/shared", model: "beta/shared", efforts: ["high"] }];
    expect(isCatalogModelAvailable(s2, null, "pi", "beta/shared")).toBe(false);
    expect(effectiveCatalogModelFor(s2, null, "pi", "beta/shared")).toBe("beta/shared");

    const piControls = controlsFor("pi", { "saved/a": "old/b" }, { old: ["new", "old"] });
    expect(
      isCatalogModelAvailable([{ id: "new/b", model: "new/b" }], piControls, "pi", "saved/a"),
    ).toBe(true);
    expect(
      effectiveCatalogModelFor([{ id: "new/b", model: "new/b" }], piControls, "pi", "saved/a"),
    ).toBe("new/b");
    expect(
      isCatalogModelAvailable(
        [{ id: "new/b", model: "new/b" }],
        controlsFor("pi", {}, { old: ["new", "old"] }),
        "pi",
        "old/b",
      ),
    ).toBe(false);

    const ladderModels = [
      { id: "prov/none", efforts: ["none"] },
      { id: "prov/empty", efforts: [] },
      { id: "prov/silent" },
    ];
    listCatalogsMock.mockResolvedValue([
      {
        host_id: "host-a",
        harness: "pi",
        fetched_at: 10,
        error: null,
        stale: false,
        models: ladderModels,
      },
    ]);
    resolveCallingDefaultsMock.mockResolvedValue({
      agent_id: "ag_pi",
      harness: "pi",
      model: "prov/none",
      effort: null,
      speed: null,
      permission: null,
      sources: { agent: "master", model: "master", effort: "none" },
      problems: [],
      notes: [],
    });
    const noneRejected = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_pi", model: "prov/none", effort: "high" },
      touched: { agent: false, model: true, effort: true },
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Pi",
    });
    expect(noneRejected.effort).toBeNull();
    expect(noneRejected.notices.some((note) => note.includes("high"))).toBe(true);
    const noneKept = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_pi", model: "prov/none", effort: "none" },
      touched: { agent: false, model: true, effort: true },
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Pi",
    });
    expect(noneKept.effort).toBe("none");
    const emptyKept = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_pi", model: "prov/empty", effort: "high" },
      touched: { agent: false, model: true, effort: true },
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Pi",
    });
    expect(emptyKept.effort).toBe("high");
    const silentKept = await resolveCallingSeed({
      projectId: "proj-1",
      hostId: "host-a",
      hostLabel: "Alpha",
      current: { agentId: "ag_pi", model: "prov/silent", effort: "high" },
      touched: { agent: false, model: true, effort: true },
      carryEnabled: false,
      carry: null,
      isAgentUsable: () => true,
      agentLabel: () => "Pi",
    });
    expect(silentKept.effort).toBe("high");
  });

  const agDecoy = { id: "alias-row", model: "neon", efforts: [] };
  const agExactNeon = { id: "neon", efforts: ["low", "high"] };

  it.each([
    ["ag-acp", "decoy-first", [agDecoy, agExactNeon]],
    ["ag-acp", "exact-first", [agExactNeon, agDecoy]],
    ["acp:ag-acp", "decoy-first", [agDecoy, agExactNeon]],
    ["acp:ag-acp", "exact-first", [agExactNeon, agDecoy]],
  ] as const)(
    "requires exact id for %s (%s) on default and explicit alias checks",
    async (harness, _order, models) => {
      expect(effectiveCatalogModelFor(models, null, harness, "neon")).toBe("neon");
      expect(isCatalogModelAvailable(models, null, harness, "neon")).toBe(true);
      expect(isCatalogModelAvailable([agDecoy], null, harness, "neon")).toBe(false);

      listCatalogsMock.mockResolvedValue([
        { host_id: "host-a", harness, fetched_at: 10, error: null, stale: false, models },
      ]);
      resolveCallingDefaultsMock.mockResolvedValue({
        agent_id: "ag_acp",
        harness,
        model: "neon",
        default_model: "neon",
        effort: "low",
        speed: null,
        permission: null,
        sources: { agent: "master", model: "master", effort: "master" },
        problems: [],
        notes: [],
      });

      const clearedDefault = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_acp", model: "", effort: "" },
        touched: { agent: false, model: true, effort: false },
        carryEnabled: true,
        carry: {
          last_agent_id: "ag_acp",
          agents: { ag_acp: { harness, model: "", effort: "high", at: 100 } },
        },
        isAgentUsable: () => true,
        agentLabel: () => "AG ACP",
      });
      expect(clearedDefault.effort).toBe("high");

      listCatalogsMock.mockResolvedValue([
        {
          host_id: "host-a",
          harness,
          fetched_at: 10,
          error: null,
          stale: false,
          models: [agDecoy],
        },
      ]);
      resolveCallingDefaultsMock.mockResolvedValue({
        agent_id: "ag_acp",
        harness,
        model: "alias-row",
        effort: null,
        speed: null,
        permission: null,
        sources: { agent: "master", model: "master", effort: "none" },
        problems: [],
        notes: [],
      });
      const rejectedAlias = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_acp", model: "neon", effort: "" },
        touched: { agent: false, model: true, effort: false },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "AG ACP",
      });
      expect(rejectedAlias.model).toBe("alias-row");
      expect(rejectedAlias.notices.some((note) => note.includes("neon"))).toBe(true);
    },
  );

  it("keeps Codex row lookup unchanged", () => {
    expect(
      effectiveCatalogModelFor(
        [{ id: "alias-codex", model: "gpt-target" }],
        null,
        "codex",
        "gpt-target",
      ),
    ).toBe("alias-codex");
  });

  it("keeps managed Pi and AG ACP catalog admission strict on exact ids", () => {
    const managedPi = [{ id: "gateway/fast", model: "gateway/fast" }];
    expect(isCatalogModelAvailable(managedPi, null, "pi", "fast")).toBe(false);
    expect(
      isCatalogModelAvailable(managedPi, controlsFor("pi", { "saved/a": "fast" }), "pi", "saved/a"),
    ).toBe(false);
    expect(isCatalogModelAvailable(managedPi, null, "pi", "gateway/fast")).toBe(true);
    expect(
      isCatalogModelAvailable(
        managedPi,
        controlsFor("pi", { "saved/a": "gateway/fast" }),
        "pi",
        "saved/a",
      ),
    ).toBe(true);
    expect(
      isCatalogModelAvailable(
        [agDecoy],
        controlsFor("ag-acp", { "saved/a": "neon" }),
        "ag-acp",
        "saved/a",
      ),
    ).toBe(false);
  });

  const alphaGw = { id: "shared", model: "alpha/shared", efforts: ["low"] };
  const betaGw = { id: "shared", model: "beta/shared", efforts: ["high"] };

  it.each([
    ["alpha-first", [alphaGw, betaGw]],
    ["beta-first", [betaGw, alphaGw]],
  ] as const)(
    "preserves gateway provider identity into effort checks (%s)",
    async (_order, models) => {
      listCatalogsMock.mockResolvedValue([
        { host_id: "host-a", harness: "pi", fetched_at: 10, error: null, stale: false, models },
      ]);
      resolveCallingDefaultsMock.mockResolvedValue({
        agent_id: "ag_pi",
        harness: "pi",
        model: "beta/shared",
        default_model: "beta/shared",
        effort: "low",
        speed: null,
        permission: null,
        sources: { agent: "master", model: "master", effort: "master" },
        problems: [],
        notes: [],
      });

      const explicitOk = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "beta/shared", effort: "high" },
        touched: { agent: false, model: true, effort: true },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(explicitOk.model).toBe("beta/shared");
      expect(explicitOk.effort).toBe("high");
      expect(explicitOk.notices).toEqual([]);

      const explicitRejected = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "beta/shared", effort: "low" },
        touched: { agent: false, model: true, effort: true },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(explicitRejected.model).toBe("beta/shared");
      expect(explicitRejected.effort).toBe("low");
      expect(explicitRejected.notices.some((note) => note.includes("low"))).toBe(true);

      const carried = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "", effort: "" },
        touched: { agent: false, model: false, effort: false },
        carryEnabled: true,
        carry: {
          last_agent_id: "ag_pi",
          agents: { ag_pi: { harness: "pi", model: "beta/shared", effort: "high", at: 100 } },
        },
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(carried.effort).toBe("high");

      const mapped = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "saved/beta", effort: "high" },
        touched: { agent: false, model: true, effort: true },
        carryEnabled: false,
        carry: null,
        agentControls: controlsFor("pi", { "saved/beta": "beta/shared" }),
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(mapped.model).toBe("saved/beta");
      expect(mapped.effort).toBe("high");

      const clearedDefault = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_pi", model: "", effort: "" },
        touched: { agent: false, model: true, effort: false },
        carryEnabled: true,
        carry: {
          last_agent_id: "ag_pi",
          agents: { ag_pi: { harness: "pi", model: "", effort: "high", at: 100 } },
        },
        isAgentUsable: () => true,
        agentLabel: () => "Pi",
      });
      expect(clearedDefault.model).toBeNull();
      expect(clearedDefault.effort).toBe("high");
    },
  );

  it.each([
    ["PI", "prov/low"],
    ["native-pi", "prov/low"],
    ["AG-ACP", "neon"],
    ["ACP:AG-ACP", "neon"],
  ] as const)(
    "normalizes non-canonical harness spelling %s before effort lookup",
    async (harness, modelId) => {
      listCatalogsMock.mockResolvedValue([
        {
          host_id: "host-a",
          harness,
          fetched_at: 10,
          error: null,
          stale: false,
          models: [{ id: modelId, efforts: ["low"] }],
        },
      ]);
      resolveCallingDefaultsMock.mockResolvedValue({
        agent_id: "ag_test",
        harness,
        model: modelId,
        effort: "low",
        speed: null,
        permission: null,
        sources: { agent: "master", model: "master", effort: "master" },
        problems: [],
        notes: [],
      });

      const rejected = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_test", model: modelId, effort: "high" },
        touched: { agent: false, model: true, effort: true },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "Agent",
      });
      expect(rejected.effort).toBe("low");
      expect(rejected.notices.some((note) => note.includes("high"))).toBe(true);

      const kept = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_test", model: modelId, effort: "low" },
        touched: { agent: false, model: true, effort: true },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "Agent",
      });
      expect(kept.effort).toBe("low");
      expect(kept.notices).toEqual([]);
    },
  );

  it("handles duplicate gateway rows and missing ids via effectiveCatalogModelFor", () => {
    const duplicateGw = [
      { id: "one", model: "omnigent/one" },
      { id: "one", model: "omnigent/one" },
    ];
    expect(effectiveCatalogModelFor(duplicateGw, null, "pi", "omnigent/one")).toBe("omnigent/one");
    const missingId = [
      { id: null, model: "omnigent/one" },
      { id: "", model: "omnigent/two" },
    ];
    expect(effectiveCatalogModelFor(missingId, null, "pi", "omnigent/one")).toBe("omnigent/one");
    expect(effectiveCatalogModelFor(missingId, null, "pi", "one")).toBe("one");
    expect(effectiveCatalogModelFor(missingId, null, "pi", "omnigent/two")).toBe("omnigent/two");
  });

  it.each([
    ["pi", "local/model", "remote/model"],
    ["pi-native", "local/model", "remote/model"],
    ["ag-acp", "local-ag", "remote-ag"],
  ] as const)(
    "does not fall back to unrelated isDefault row when %s server default is missing",
    async (harness, localId, remoteId) => {
      listCatalogsMock.mockResolvedValue([
        {
          host_id: "host-a",
          harness,
          fetched_at: 10,
          error: null,
          stale: false,
          models: [{ id: localId, isDefault: true, efforts: ["low"] }],
        },
      ]);
      resolveCallingDefaultsMock.mockResolvedValue({
        agent_id: "ag_test",
        harness,
        model: localId,
        default_model: remoteId,
        effort: "low",
        speed: null,
        permission: null,
        sources: { agent: "master", model: "master", effort: "master" },
        problems: [],
        notes: [],
      });

      const clearedTouched = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_test", model: "", effort: "high" },
        touched: { agent: false, model: true, effort: true },
        carryEnabled: false,
        carry: null,
        isAgentUsable: () => true,
        agentLabel: () => "Agent",
      });
      expect(clearedTouched.model).toBeNull();
      expect(clearedTouched.effort).toBe("high");
      expect(clearedTouched.notices).toEqual([]);

      const clearedCarried = await resolveCallingSeed({
        projectId: "proj-1",
        hostId: "host-a",
        hostLabel: "Alpha",
        current: { agentId: "ag_test", model: "", effort: "" },
        touched: { agent: false, model: true, effort: false },
        carryEnabled: true,
        carry: {
          last_agent_id: "ag_test",
          agents: { ag_test: { harness, model: "", effort: "high", at: 100 } },
        },
        isAgentUsable: () => true,
        agentLabel: () => "Agent",
      });
      expect(clearedCarried.model).toBeNull();
      expect(clearedCarried.effort).toBe("high");
      expect(clearedCarried.notices).toEqual([]);
    },
  );
});
