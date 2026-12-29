import { describe, expect, it } from "vitest";
import type { NativeModelOption } from "@/lib/types";
import {
  effortLevelsFor,
  findPiModelRow,
  startEffortLevelsFor,
  reconcileEffortOnModelChange,
  reconcileStartEffortOnModelChange,
} from "./modelEffortOptions";

const rows: NativeModelOption[] = [
  {
    id: "model-a",
    supportedReasoningEfforts: [{ reasoningEffort: "low" }, { reasoningEffort: "high" }],
  },
  { id: "model-b", supportedReasoningEfforts: [{ reasoningEffort: "medium" }] },
];

describe("startEffortLevelsFor", () => {
  it("offers startup-only ACP efforts without exposing them to running sessions", () => {
    const models = [
      { id: "agent-model", isActive: true, efforts: [], start_efforts: ["low", "high"] },
    ];
    expect(startEffortLevelsFor("acp:agent", models, null)).toEqual(["low", "high"]);
    expect(effortLevelsFor("acp", models, null)).toEqual([]);
    expect(
      startEffortLevelsFor("acp:agent", [{ ...models[0], efforts: ["medium"] }], null),
    ).toEqual(["medium"]);
  });
});

describe("effortLevelsFor", () => {
  it("keeps ACP effort-only data usable without adopting a model shortlist", () => {
    const models = [{ id: "__default__", isDefault: true, efforts: ["precise"] }];
    expect(effortLevelsFor("acp:neutral", models, "agent-current-model")).toEqual(["precise"]);
  });
  it.each(["acp:neutral", "ag-acp"])("uses the advertised ladder for %s", (harness) => {
    const models = [
      { id: "a", isDefault: true, efforts: ["quick", "deliberate"] },
      { id: "b", efforts: [] },
    ];
    expect(effortLevelsFor(harness, models, "a")).toEqual(["quick", "deliberate"]);
    expect(effortLevelsFor(harness, models, "b")).toEqual([]);
    expect(effortLevelsFor(harness, models, null)).toEqual(["quick", "deliberate"]);
    expect(effortLevelsFor(harness, [], null)).toEqual([]);
  });
  it.each([
    ["claude-native", ["low", "medium", "high", "xhigh", "max"]],
    ["codex-native", ["low", "high"]],
    ["devin-native", ["low", "high"]],
    ["pi-native", ["low", "high"]],
    ["pi", ["low", "high"]],
    ["claude-sdk", ["low", "medium", "high", "xhigh", "max"]],
    ["codex", ["low", "high"]],
    [null, null],
  ])("returns the ladder for %s", (harness, expected) => {
    expect(effortLevelsFor(harness, rows, "model-a")).toEqual(expected);
  });
  it("uses Pi's active ladder and requires a unique model when the provider is omitted", () => {
    const models = [
      { id: "first/available", isActive: true, efforts: ["none", "low"] },
      { id: "second/available", efforts: ["high", "max"] },
      { id: "second/no-reasoning", efforts: ["none"] },
    ];
    expect(effortLevelsFor("pi", models, null)).toEqual(["none", "low"]);
    expect(effortLevelsFor("pi", models, "available")).toEqual([]);
    expect(effortLevelsFor("pi", models, "second/available")).toEqual(["high", "max"]);
    expect(startEffortLevelsFor("pi", models, "no-reasoning")).toEqual(["none"]);
    expect(reconcileEffortOnModelChange("pi", models, "no-reasoning", "high")).toBeNull();
  });

  it("matches Pi nested, gateway, and alias rows without order-dependent collisions", () => {
    const nested = [
      {
        id: "openrouter/anthropic/claude-sonnet",
        model: "openrouter/anthropic/claude-sonnet",
        efforts: ["low", "high"],
      },
      { id: "alpha/beta/shared", model: "beta/shared", efforts: ["high"] },
    ];
    expect(findPiModelRow(nested, "openrouter/anthropic/claude-sonnet")?.id).toBe(
      "openrouter/anthropic/claude-sonnet",
    );
    expect(findPiModelRow(nested, "anthropic/claude-sonnet")).toBeUndefined();
    expect(findPiModelRow(nested, "claude-sonnet")).toBeUndefined();
    expect(effortLevelsFor("pi", nested, "anthropic/claude-sonnet")).toEqual([]);
    expect(findPiModelRow(nested, "alpha/beta/shared")?.id).toBe("alpha/beta/shared");
    expect(findPiModelRow(nested, "beta/shared")).toBeUndefined();
    expect(findPiModelRow(nested, "shared")).toBeUndefined();
    expect(effortLevelsFor("pi", nested, "beta/shared")).toEqual([]);

    // Live gateway Pi rows can carry unprefixed `id` with `provider/<id>` in `model`.
    const gateway = [
      { id: "claude-sonnet-5-5", model: "omnigent/claude-sonnet-5-5", efforts: ["low", "high"] },
      {
        id: "moonshotai/kimi-k2.6",
        model: "omnigent/moonshotai/kimi-k2.6",
        efforts: ["low", "high"],
      },
    ];
    expect(findPiModelRow(gateway, "claude-sonnet-5-5")?.id).toBe("claude-sonnet-5-5");
    expect(findPiModelRow(gateway, "omnigent/claude-sonnet-5-5")?.id).toBe("claude-sonnet-5-5");
    expect(findPiModelRow(gateway, "other/claude-sonnet-5-5")).toBeUndefined();
    expect(findPiModelRow(gateway, "a/b/claude-sonnet-5-5")).toBeUndefined();
    expect(findPiModelRow(gateway, "moonshotai/kimi-k2.6")?.id).toBe("moonshotai/kimi-k2.6");
    expect(findPiModelRow(gateway, "omnigent/moonshotai/kimi-k2.6")?.id).toBe(
      "moonshotai/kimi-k2.6",
    );

    const aliasRow = { id: "shared", model: "omnigent/shared", efforts: ["low"] };
    const exactRow = {
      id: "omnigent/shared",
      model: "proxy/omnigent/shared",
      efforts: ["high", "xhigh"],
    };
    for (const ordered of [
      [aliasRow, exactRow],
      [exactRow, aliasRow],
    ]) {
      expect(effortLevelsFor("pi", ordered, "omnigent/shared")).toEqual(["high", "xhigh"]);
      expect(effortLevelsFor("pi", ordered, "shared")).toEqual(["low"]);
    }

    const dupGwA = { id: "one", model: "omnigent/one", efforts: ["low"] };
    const dupGwB = { id: "one", model: "omnigent/one", efforts: ["high"] };
    for (const ordered of [
      [dupGwA, dupGwB],
      [dupGwB, dupGwA],
    ]) {
      expect(findPiModelRow(ordered, "omnigent/one")).toBeUndefined();
    }

    const alphaShared = { id: "alpha/shared", model: "shared", efforts: ["high", "xhigh"] };
    const betaShared = { id: "beta/shared", model: "shared", efforts: [] };
    for (const ordered of [
      [alphaShared, betaShared],
      [betaShared, alphaShared],
    ]) {
      expect(effortLevelsFor("pi", ordered, "alpha/shared")).toEqual(["high", "xhigh"]);
      expect(effortLevelsFor("pi", ordered, "beta/shared")).toEqual([]);
      expect(findPiModelRow(ordered, "shared")).toBeUndefined();
      expect(effortLevelsFor("pi", ordered, "shared")).toEqual([]);
      expect(findPiModelRow(ordered, "other/shared")).toBeUndefined();
    }

    const prefixed = { id: "alpha/shared", efforts: ["high"] };
    const bare = { id: "shared", efforts: ["low"] };
    for (const ordered of [
      [prefixed, bare],
      [bare, prefixed],
    ]) {
      expect(effortLevelsFor("pi", ordered, "shared")).toEqual(["low"]);
    }

    expect(
      findPiModelRow([{ id: "", model: "omnigent/", efforts: ["low"] }], "omnigent/"),
    ).toBeUndefined();
    const missingIdRow = {
      model: "omnigent/one",
      efforts: ["low"],
    } as unknown as NativeModelOption;
    expect(findPiModelRow([missingIdRow], "omnigent/one")).toBeUndefined();
    expect(findPiModelRow([missingIdRow], "one")).toBeUndefined();
  });

  it("filters pi-native efforts per model and falls back when a model omits metadata", () => {
    const models = [
      { id: "prov/reasoning", isDefault: true, efforts: ["low", "high"] },
      { id: "prov/plain", efforts: ["none"] },
      { id: "prov/unknown" },
    ];
    expect(effortLevelsFor("pi-native", models, "prov/reasoning")).toEqual(["low", "high"]);
    expect(effortLevelsFor("pi-native", models, "prov/plain")).toEqual(["none"]);
    expect(effortLevelsFor("pi-native", models, null)).toEqual(["low", "high"]);
    expect(effortLevelsFor("pi-native", models, "prov/unknown")).toEqual([
      "none",
      "minimal",
      "low",
      "medium",
      "high",
      "xhigh",
      "max",
    ]);
    expect(effortLevelsFor("pi-native", [], null)).toEqual([
      "none",
      "minimal",
      "low",
      "medium",
      "high",
      "xhigh",
      "max",
    ]);
    expect(reconcileEffortOnModelChange("pi-native", models, "prov/plain", "high")).toBeNull();
    expect(reconcileEffortOnModelChange("pi-native", models, "prov/reasoning", "high")).toBe(
      "high",
    );
  });

  it("uses the selected model's efforts and leaves unknown models empty", () => {
    expect(effortLevelsFor("codex-native", rows, "model-b")).toEqual(["medium"]);
    expect(effortLevelsFor("codex", rows, "model-b")).toEqual(["medium"]);
    expect(effortLevelsFor("codex", rows, null)).toEqual([]);
    expect(effortLevelsFor("devin-native", rows, null)).toEqual([]);
  });
});

describe("reconcileEffortOnModelChange", () => {
  it.each([
    ["codex-native", "model-a", "high", "high"],
    ["codex-native", "model-b", "high", null],
    ["codex-native", null, "high", null],
    ["codex-native", "model-b", null, null],
    ["codex", "model-a", "high", "high"],
    ["codex", "model-b", "high", null],
    ["codex", null, "high", null],
    ["devin-native", "model-b", "high", "high"],
    ["claude-native", "model-b", "high", "high"],
    ["pi-native", "model-b", "high", null],
    ["pi-native", "model-a", "high", "high"],
    ["claude-sdk", "model-b", "high", "high"],
    [null, "model-b", "high", "high"],
  ])("reconciles %s on %s", (harness, model, effort, expected) => {
    expect(reconcileEffortOnModelChange(harness, rows, model, effort)).toBe(expected);
  });
});

describe("reconcileStartEffortOnModelChange", () => {
  const models = [
    { id: "a", isActive: true, efforts: [], start_efforts: ["high"] },
    { id: "b", efforts: [], start_efforts: ["high"] },
    { id: "c", efforts: [], start_efforts: ["low"] },
    { id: "d", efforts: ["low"], start_efforts: ["high"] },
  ];
  it.each([
    ["a", "high"],
    ["b", "high"],
    ["c", null],
    ["d", null],
    [null, "high"],
  ])("reconciles startup effort for model %s without enabling live effort", (model, expected) => {
    expect(reconcileStartEffortOnModelChange("acp:neutral", models, model, "high")).toBe(expected);
    expect(reconcileEffortOnModelChange("acp:neutral", models, model, "high")).toBeNull();
  });
  it("keeps non-ACP model reconciliation unchanged", () => {
    expect(reconcileStartEffortOnModelChange("codex", rows, "model-a", "high")).toBe("high");
    expect(reconcileStartEffortOnModelChange("codex", rows, "model-b", "high")).toBeNull();
    expect(reconcileStartEffortOnModelChange("claude-sdk", rows, "model-b", "high")).toBe("high");
  });
});

it("filters Antigravity efforts per model and clears an unsupported pick", () => {
  const models = [
    {
      id: "gemini-4-hydrogen",
      displayName: "Gemini 4 Hydrogen",
      efforts: ["low", "medium", "high", "xhigh"],
    },
    {
      id: "claude-sonnet-5-5",
      displayName: "Claude Sonnet 5.5",
      efforts: ["low", "medium", "high", "max"],
    },
    {
      id: "claude-opus-5-5",
      displayName: "Claude Opus 5.5",
      efforts: ["low", "medium", "high"],
    },
    { id: "gpt-oss", displayName: "GPT-OSS", efforts: ["medium"] },
  ];
  expect(effortLevelsFor("antigravity-native", models, "gemini-4-hydrogen")).toEqual([
    "low",
    "medium",
    "high",
    "xhigh",
  ]);
  expect(effortLevelsFor("antigravity-native", models, "Gemini 4 Hydrogen (High)")).toEqual([
    "low",
    "medium",
    "high",
    "xhigh",
  ]);
  expect(effortLevelsFor("antigravity-native", models, "Gemini 4 Hydrogen (XHigh)")).toEqual([
    "low",
    "medium",
    "high",
    "xhigh",
  ]);
  expect(effortLevelsFor("antigravity-native", models, "gemini-4-hydrogen-high")).toEqual([
    "low",
    "medium",
    "high",
    "xhigh",
  ]);
  expect(effortLevelsFor("antigravity-native", models, "claude-sonnet-5-5")).toEqual([
    "low",
    "medium",
    "high",
  ]);
  expect(effortLevelsFor("antigravity-native", models, "claude-opus-5-5")).toEqual([
    "low",
    "medium",
    "high",
  ]);
  expect(effortLevelsFor("antigravity-native", models, "Claude Opus 5.5 (High)")).toEqual([
    "low",
    "medium",
    "high",
  ]);
  expect(effortLevelsFor("antigravity-native", models, "gpt-oss")).toEqual(["medium"]);
  expect(effortLevelsFor("antigravity-native", rows, "model-b")).toEqual(["medium"]);
  expect(effortLevelsFor("antigravity-native", models, "unknown")).toEqual([]);
  expect(reconcileEffortOnModelChange("antigravity-native", models, "gpt-oss", "high")).toBeNull();
  expect(
    reconcileEffortOnModelChange("antigravity-native", models, "claude-opus-5-5", "xhigh"),
  ).toBeNull();
  expect(
    reconcileEffortOnModelChange("antigravity-native", models, "Claude Opus 5.5 (High)", "xhigh"),
  ).toBeNull();
  expect(
    reconcileEffortOnModelChange("antigravity-native", models, "gemini-4-hydrogen", "xhigh"),
  ).toBe("xhigh");
  expect(
    reconcileEffortOnModelChange("antigravity-native", models, "Gemini 4 Hydrogen (High)", "xhigh"),
  ).toBe("xhigh");
});

describe("persistent effort gating", () => {
  const codexCatalog: NativeModelOption[] = [
    {
      id: "gpt-6.3-astra",
      isDefault: true,
      supportedReasoningEfforts: [
        { reasoningEffort: "low" },
        { reasoningEffort: "high" },
        { reasoningEffort: "ultra" },
        { reasoningEffort: "persistent" },
      ],
    },
    {
      id: "gpt-6.2-astra",
      supportedReasoningEfforts: [
        { reasoningEffort: "low" },
        { reasoningEffort: "high" },
        { reasoningEffort: "xhigh" },
      ],
    },
  ];

  it("exposes persistent only on codex-native with explicit allowPersistent opt-in", () => {
    // Hidden by default for presets/defaults/non-session pickers and non-codex-native harnesses.
    expect(effortLevelsFor("codex-native", codexCatalog, "gpt-6.3-astra")).toEqual([
      "low",
      "high",
      "ultra",
    ]);
    expect(
      effortLevelsFor("codex", codexCatalog, "gpt-6.3-astra", { allowPersistent: true }),
    ).toEqual(["low", "high", "ultra"]);
    expect(
      effortLevelsFor("acp:cursor", [{ id: "m", efforts: ["high", "persistent"] }], "m", {
        allowPersistent: true,
      }),
    ).toEqual(["high"]);

    // Allowed on codex-native for catalog-supported models when allowPersistent=true.
    expect(
      effortLevelsFor("codex-native", codexCatalog, "gpt-6.3-astra", { allowPersistent: true }),
    ).toEqual(["low", "high", "ultra", "persistent"]);
    expect(
      effortLevelsFor("codex-native", codexCatalog, "gpt-6.2-astra", { allowPersistent: true }),
    ).toEqual(["low", "high", "xhigh"]);
    expect(
      startEffortLevelsFor("codex-native", codexCatalog, "gpt-6.3-astra", {
        allowPersistent: true,
      }),
    ).toContain("persistent");
    expect(
      reconcileStartEffortOnModelChange(
        "codex-native",
        codexCatalog,
        "gpt-6.2-astra",
        "persistent",
        { allowPersistent: true },
      ),
    ).toBeNull();
  });
});
