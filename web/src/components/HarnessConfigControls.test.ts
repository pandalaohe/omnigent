import { describe, expect, it } from "vitest";
// Upstream's own label semantics (show the provider model id), tested at the
// module that holds them. HarnessConfigControls re-points to this branch's
// advertised-name form while the composer redesign is deferred.
import { defaultModelLabel, nativeModelLabel } from "@/lib/composerModelLabel";
import {
  CLAUDE_NATIVE_EFFORTS,
  PI_NATIVE_EFFORTS,
  nativeEffortOptions,
} from "./HarnessConfigControls";

describe("nativeEffortOptions", () => {
  const codexCatalog = [
    {
      id: "gpt-5.5",
      isDefault: true,
      supportedReasoningEfforts: [{ reasoningEffort: "medium" }, { reasoningEffort: "xhigh" }],
    },
    { id: "gpt-mini", supportedReasoningEfforts: [{ reasoningEffort: "low" }] },
  ];

  it("returns the fixed Claude Code ladder and falls back to the Pi ladder without metadata", () => {
    expect(nativeEffortOptions("claude-native", [], null)).toBe(CLAUDE_NATIVE_EFFORTS);
    expect(nativeEffortOptions("pi-native", [], "any")).toEqual(PI_NATIVE_EFFORTS);
  });

  it("filters pi-native efforts per model when catalog metadata is present", () => {
    const piCatalog = [
      { id: "prov/reasoning", isDefault: true, efforts: ["low", "high"] },
      { id: "prov/plain", efforts: ["none"] },
    ];
    expect(nativeEffortOptions("pi-native", piCatalog, "prov/reasoning")).toEqual([
      { value: "low", label: "Low" },
      { value: "high", label: "High" },
    ]);
    expect(nativeEffortOptions("pi-native", piCatalog, "prov/plain")).toEqual([
      { value: "none", label: "None" },
    ]);
    expect(nativeEffortOptions("pi-native", piCatalog, null)).toEqual([
      { value: "low", label: "Low" },
      { value: "high", label: "High" },
    ]);
  });

  it("reads Codex levels from the pinned model, else the catalog default", () => {
    expect(nativeEffortOptions("codex-native", codexCatalog, "gpt-mini")).toEqual([
      { value: "low", label: "Low" },
    ]);
    expect(nativeEffortOptions("codex-native", codexCatalog, "")).toEqual([
      { value: "medium", label: "Medium" },
      { value: "xhigh", label: "xHigh" },
    ]);
    expect(nativeEffortOptions("codex-native", [], null)).toEqual([]);
  });

  it("returns null for harnesses without a create-time effort", () => {
    expect(nativeEffortOptions("cursor-native", codexCatalog, null)).toBeNull();
    expect(nativeEffortOptions(null, [], null)).toBeNull();
  });

  it("gates Persistent effort to opt-in codex-native catalogs", () => {
    const astraCatalog = [
      {
        id: "gpt-6.3-astra",
        isDefault: true,
        supportedReasoningEfforts: [{ reasoningEffort: "high" }, { reasoningEffort: "persistent" }],
      },
      {
        id: "gpt-6.2-astra",
        supportedReasoningEfforts: [{ reasoningEffort: "high" }],
      },
    ];
    expect(nativeEffortOptions("codex-native", astraCatalog, "gpt-6.3-astra")).toEqual([
      { value: "high", label: "High" },
    ]);
    expect(
      nativeEffortOptions("codex-native", astraCatalog, "gpt-6.3-astra", {
        allowPersistent: true,
      }),
    ).toEqual([
      { value: "high", label: "High" },
      { value: "persistent", label: "Persistent" },
    ]);
    expect(
      nativeEffortOptions("codex-native", astraCatalog, "gpt-6.2-astra", {
        allowPersistent: true,
      }),
    ).toEqual([{ value: "high", label: "High" }]);
  });
});

describe("nativeModelLabel", () => {
  it.each([
    ["system.ai.claude-opus-4-6", "Opus"],
    ["system.ai.claude-opus-4-8[1m]", "Opus"],
    ["databricks-claude-sonnet-4-6", "Sonnet"],
    ["claude-haiku-4-5-20251001", "Haiku"],
    ["claude-sonnet-5[1m]", "Sonnet (1M context)"],
  ])("shows the advertised display name for %s", (model, displayName) => {
    expect(nativeModelLabel({ id: "alias", model, displayName })).toBe(displayName);
  });

  it("uses the display name when the catalog omits model", () => {
    expect(nativeModelLabel({ id: "claude-opus-4-6", displayName: "Opus" })).toBe("Opus");
  });

  it("does not guess the version of an unresolved alias", () => {
    expect(nativeModelLabel({ id: "opus", displayName: "Opus" })).toBe("Opus");
    expect(nativeModelLabel({ id: "opus" })).toBe("opus");
  });

  it("preserves explicit catalog labels and other vendors", () => {
    expect(
      nativeModelLabel({ id: "opus", model: "claude-opus-4-6", displayName: "Team model" }),
    ).toBe("Team model");
    expect(
      nativeModelLabel({ id: "opus", model: "claude-opus-4-6", displayName: "Opus 4.6" }),
    ).toBe("Opus 4.6");
    expect(nativeModelLabel({ id: "gpt-5.5", displayName: "GPT-5.5" })).toBe("GPT-5.5");
  });

  it("uses the same resolved name for the default choice", () => {
    expect(
      defaultModelLabel([
        { id: "opus", model: "claude-opus-4-6", displayName: "Opus", isDefault: true },
      ]),
    ).toBe("Default (Opus)");
  });
});
