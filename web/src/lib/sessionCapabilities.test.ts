// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  effortLevelsForFamily,
  SANDBOX_SWITCH_HOST_UNSUPPORTED,
  sessionActionRestrictions,
  supportsEffortControl,
  permissionTierSwitchDisabledReason,
  PERMISSION_TIER_BLOCKED,
} from "./sessionCapabilities";

describe("permission tier switch gate", () => {
  const ready = {
    permissionTier: "auto",
    permissionTierRevision: 3,
    permissionTierState: "ready" as const,
    permissionTiersCapability: true,
    status: "idle",
  };
  it("allows only a confirmed idle revision", () => {
    expect(permissionTierSwitchDisabledReason(ready)).toBeUndefined();
    expect(
      permissionTierSwitchDisabledReason({ ...ready, permissionTiersCapability: false }),
    ).toBeDefined();
    expect(
      permissionTierSwitchDisabledReason({ ...ready, permissionTierRevision: null }),
    ).toBeDefined();
    expect(permissionTierSwitchDisabledReason({ ...ready, status: "running" })).toBeDefined();
    expect(
      permissionTierSwitchDisabledReason({ ...ready, pendingElicitations: [{}] }),
    ).toBeDefined();
  });
  it("allows a confirmed idle full tier and names blocked recovery", () => {
    expect(
      permissionTierSwitchDisabledReason({ ...ready, permissionTier: "full" }),
    ).toBeUndefined();
    expect(permissionTierSwitchDisabledReason({ ...ready, permissionTierState: "blocked" })).toBe(
      PERMISSION_TIER_BLOCKED,
    );
  });
});

describe("session action restrictions", () => {
  it("keeps host switching restricted for the managed snapshot without access to its host record", () => {
    expect(sessionActionRestrictions({ labels: { "omnigent.host_type": "managed" } })).toEqual({
      switchHostDisabledReason: SANDBOX_SWITCH_HOST_UNSUPPORTED,
    });
  });

  it.each(["arclet", "lakebox"])(
    "keeps host switching restricted for the %s provider when the session has no synthetic label",
    (provider) => {
      expect(sessionActionRestrictions({ labels: {} }, { sandbox_provider: provider })).toEqual({
        switchHostDisabledReason: SANDBOX_SWITCH_HOST_UNSUPPORTED,
      });
    },
  );

  it("keeps host switching restricted for other sandbox providers, including repository labels", () => {
    expect(
      sessionActionRestrictions(
        { labels: { "omnigent.sandbox.repo": "https://github.com/org/repo" } },
        { sandbox_provider: "modal" },
      ),
    ).toEqual({ switchHostDisabledReason: SANDBOX_SWITCH_HOST_UNSUPPORTED });
  });

  it("keeps ordinary hosts switchable", () => {
    expect(sessionActionRestrictions({ labels: {} }, { sandbox_provider: null })).toEqual({
      switchHostDisabledReason: undefined,
    });
  });
});

describe("effortLevelsForFamily", () => {
  it("mirrors the server ladders for each declared family", () => {
    expect(effortLevelsForFamily("anthropic")).toEqual(["low", "medium", "high", "xhigh", "max"]);
    expect(effortLevelsForFamily("openai")).toEqual([
      "none",
      "minimal",
      "low",
      "medium",
      "high",
      "xhigh",
    ]);
    expect(effortLevelsForFamily("gemini")).toEqual(["low", "medium", "high"]);
    expect(effortLevelsForFamily("antigravity")).toEqual(["low", "medium", "high", "xhigh"]);
    expect(effortLevelsForFamily("copilot")).toEqual(["low", "medium", "high", "xhigh"]);
    expect(effortLevelsForFamily("pi")).toEqual([
      "none",
      "minimal",
      "low",
      "medium",
      "high",
      "xhigh",
      "max",
    ]);
  });

  it("offers no ladder for none, codex-native (per-model), unknown, or absent", () => {
    // codex-native's ladder comes from the model catalog, not a fixed family.
    for (const family of ["none", "codex-native", "made-up", null, undefined]) {
      expect(effortLevelsForFamily(family)).toEqual([]);
    }
  });
});

describe("supportsEffortControl with a declared effort family", () => {
  it("resolves the Codex SDK family from the selected model, without a guessed ladder", () => {
    const models = [
      {
        id: "model-a",
        supportedReasoningEfforts: ["none", "minimal", "max", "ultra"].map((reasoningEffort) => ({
          reasoningEffort,
        })),
      },
      { id: "model-b", supportedReasoningEfforts: [] },
    ];
    const session = {
      harness: "codex",
      modelOverride: "model-a",
      llmModel: "model-b",
      codexModelOptions: models,
    };
    expect(supportsEffortControl(session, "codex-native")).toBe(true);
    expect(
      supportsEffortControl(
        { ...session, modelOverride: null, llmModel: "model-a" },
        "codex-native",
      ),
    ).toBe(true);
    expect(supportsEffortControl({ ...session, modelOverride: "model-b" }, "codex-native")).toBe(
      false,
    );
    expect(supportsEffortControl({ ...session, modelOverride: "unknown" }, "codex-native")).toBe(
      false,
    );
    expect(supportsEffortControl({ ...session, codexModelOptions: [] }, "codex-native")).toBe(
      false,
    );
    expect(supportsEffortControl({ ...session, parentSessionId: "parent" }, "codex-native")).toBe(
      false,
    );
  });
  it("shows the dial for a top-level label-less SDK session whose family has a ladder", () => {
    // WHY: claude-sdk / codex carry no wrapper label; their effort reaches the
    // executor through the session's reasoning_effort, so the family is the gate.
    expect(supportsEffortControl({ labels: {}, harness: "claude-sdk" }, "anthropic")).toBe(true);
    expect(supportsEffortControl({ labels: {}, harness: "codex" }, "openai")).toBe(true);
  });

  it("still fails closed without a family, or with one that has no ladder", () => {
    expect(supportsEffortControl({ labels: {}, harness: "claude-sdk" })).toBe(false);
    expect(supportsEffortControl({ labels: {}, harness: "claude-sdk" }, null)).toBe(false);
    expect(supportsEffortControl({ labels: {}, harness: "cursor-native" }, "none")).toBe(false);
  });

  it("never gives a sub-agent child a dial, even with a ladder", () => {
    expect(
      supportsEffortControl(
        { labels: {}, harness: "claude-sdk", parentSessionId: "parent" },
        "anthropic",
      ),
    ).toBe(false);
  });

  it("keeps configured inference outside the SDK effort controls", () => {
    expect(
      supportsEffortControl(
        { labels: {}, harness: "claude-sdk", inferenceConfigured: true },
        "anthropic",
      ),
    ).toBe(false);
  });

  it("leaves the native wrapper-label gate exactly as before", () => {
    expect(supportsEffortControl({ labels: { "omnigent.wrapper": "claude-code-native-ui" } })).toBe(
      true,
    );
    expect(supportsEffortControl({ labels: { "omnigent.wrapper": "cursor-native-ui" } })).toBe(
      false,
    );
    // A labelled native row ignores the family entirely.
    expect(
      supportsEffortControl({ labels: { "omnigent.wrapper": "cursor-native-ui" } }, "anthropic"),
    ).toBe(false);
    expect(supportsEffortControl(null, "anthropic")).toBe(false);
  });
});

it("gates ACP effort on the live session advertisement", () => {
  const session = {
    harness: "acp:neutral",
    codexModelOptions: [{ id: "model-a", isDefault: true, efforts: ["deliberate"] }],
  };
  expect(supportsEffortControl({ harness: "acp:neutral" })).toBe(false);
  expect(supportsEffortControl(session)).toBe(true);
  expect(
    supportsEffortControl(session, null, [{ id: "model-b", isDefault: true, efforts: [] }]),
  ).toBe(false);
});

it("uses the active ACP model without changing the reset default", () => {
  const session = { harness: "acp:neutral" };
  const rows = [
    { id: "a", isDefault: true, isActive: false, efforts: ["quick"] },
    { id: "b", isDefault: false, isActive: true, efforts: [] },
  ];
  expect(supportsEffortControl(session, null, rows)).toBe(false);
  rows[1].efforts = ["deliberate"];
  expect(supportsEffortControl(session, null, rows)).toBe(true);
});

it("shows the effort picker for pi child sessions when the model supports effort", () => {
  const rows = [
    { id: "prov/reasoning", isActive: true, efforts: ["none", "high"] },
    { id: "prov/empty", efforts: [] },
  ];
  expect(
    supportsEffortControl(
      {
        harness: "pi",
        parentSessionId: "parent",
        modelOverride: "prov/reasoning",
        codexModelOptions: rows,
      },
      "pi",
    ),
  ).toBe(true);
  expect(
    supportsEffortControl(
      {
        harness: "pi",
        parentSessionId: "parent",
        modelOverride: "prov/empty",
        codexModelOptions: rows,
      },
      "pi",
    ),
  ).toBe(false);
});
