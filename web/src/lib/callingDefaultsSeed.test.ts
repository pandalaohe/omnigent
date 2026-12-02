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

describe("calling-defaults model mapping seed", () => {
  beforeEach(() => {
    resolveCallingDefaultsMock.mockReset();
    listCatalogsMock.mockReset();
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
});
