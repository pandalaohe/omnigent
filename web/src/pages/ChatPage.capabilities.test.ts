// @vitest-environment node
import { describe, expect, it } from "vitest";
import {
  effortLevelsForConv,
  modelPickerKindForConv,
  shouldShowEffortPicker,
  shouldShowModelPicker,
  shouldShowPermissionModeControl,
  shouldShowCodexApprovalModeControl,
} from "./ChatPage";
import {
  effortAfterModelChange,
  selectedModelForPicker,
  sdkEffortFamilyForHarness,
} from "@/lib/composerCapabilities";
import { sdkPermissionOptions } from "@/lib/sdkPermissionModes";

// These pin the composer capability gates (effort levels, model picker, effort
// picker). Wrapper labels are authoritative; the resolved harness is the fallback
// for any session with no presentation label — chat-first custom Codex agents,
// and sessions created before their harness was renamed (the ACP-era Devin rows).
// Other label-less harnesses still fail closed, as does a native sub-agent child.

const NATIVE = "claude-code-native-ui";

describe("permission controls", () => {
  it("offers SDK modes for unwrapped SDK sessions and keeps native gates", () => {
    const claude = { labels: {}, harness: "claude-sdk" };
    const codex = { labels: {}, harness: "codex" };
    expect(shouldShowPermissionModeControl(claude)).toBe(true);
    expect(shouldShowCodexApprovalModeControl(claude)).toBe(false);
    expect(sdkPermissionOptions(claude.harness)?.map((mode) => mode.value)).toEqual([
      "default",
      "auto",
      "acceptEdits",
      "plan",
      "dontAsk",
      "bypassPermissions",
    ]);
    expect(shouldShowCodexApprovalModeControl(codex)).toBe(true);
    expect(shouldShowPermissionModeControl(codex)).toBe(false);
    expect(sdkPermissionOptions(codex.harness)?.map((mode) => mode.value)).toEqual([
      "ask-for-approval",
      "approve-for-me",
      "full-access",
      "read-only",
    ]);
    expect(shouldShowPermissionModeControl({ labels: { "omnigent.wrapper": NATIVE } })).toBe(true);
    expect(
      shouldShowCodexApprovalModeControl({ labels: { "omnigent.wrapper": "codex-native-ui" } }),
    ).toBe(true);
    expect(shouldShowPermissionModeControl({ ...claude, inferenceConfigured: true })).toBe(false);
    expect(shouldShowCodexApprovalModeControl({ ...codex, inferenceConfigured: true })).toBe(false);
    expect(
      shouldShowPermissionModeControl({
        harness: "claude-sdk",
        labels: { "omnigent.wrapper": "other" },
      }),
    ).toBe(false);
    expect(sdkPermissionOptions("other")).toBeNull();
  });
});

it.each([
  { kind: "claude", requested: "request", reported: "report", expected: "report" },
  { kind: "codex", requested: "request", reported: "", expected: "request" },
  { kind: "claude", requested: "request", reported: "wire-model", expected: "catalog-row" },
  {
    kind: "claude",
    requested: "opus",
    reported: "system.ai.claude-opus-4-8[1m]",
    expected: "opus[1m]",
  },
  {
    kind: "codex",
    requested: "opus",
    reported: "SYSTEM.AI.CLAUDE-OPUS-4-8[1M]",
    expected: "opus[1m]",
  },
  {
    kind: "claude",
    requested: "opus",
    reported: "system.ai.claude-sonnet-5[1m]",
    expected: "system.ai.claude-sonnet-5[1m]",
  },
  { kind: "configured", requested: null, reported: "report", expected: "report" },
] as const)(
  "resolves the selected model from $kind request=$requested report=$reported",
  ({ kind, requested, reported, expected }) => {
    expect(
      selectedModelForPicker(
        kind,
        [
          { id: "catalog-row", model: "wire-model" },
          { id: "opus", model: "claude-opus-4-8" },
          { id: "opus[1m]", model: "claude-opus-4-8[1m]" },
          { id: "sonnet", model: "claude-sonnet-5" },
        ],
        requested,
        reported,
      ),
    ).toBe(expected);
  },
);

it.each([
  { effort: null, expected: null },
  { effort: "unsupported", expected: null },
  { effort: "high", expected: "high" },
])("preserves only compatible explicit effort ($effort)", ({ effort, expected }) => {
  expect(effortAfterModelChange(effort, ["low", "high"])).toBe(expected);
});

it("uses declared effort families only for SDK harnesses", () => {
  const families = { "claude-sdk": "anthropic", "antigravity-native": "gemini" };
  expect(sdkEffortFamilyForHarness("claude-sdk", families)).toBe("anthropic");
  expect(sdkEffortFamilyForHarness("antigravity-native", families)).toBeNull();
  expect(sdkEffortFamilyForHarness(null, families)).toBeNull();
});

describe("effortLevelsForConv", () => {
  it("shows ACP effort and model entry for an uncurated session", () => {
    const conv = { labels: {}, harness: "acp" };
    const rows = [{ id: "__default__", isDefault: true, isActive: true, efforts: ["precise"] }];
    expect(shouldShowModelPicker(conv, rows)).toBe(true);
    expect(shouldShowEffortPicker(conv, null, rows)).toBe(true);
    expect(effortLevelsForConv(conv, rows, "agent-current-model")).toEqual(["precise"]);
  });
  it("returns the extended ladder (xhigh, max) for claude-code-native-ui", () => {
    // WHY: claude-native exposes the full reasoning ladder; dropping xhigh/max
    // here would silently cap those sessions at "high".
    expect(effortLevelsForConv({ labels: { "omnigent.wrapper": NATIVE } })).toEqual([
      "low",
      "medium",
      "high",
      "xhigh",
      "max",
    ]);
  });

  it("returns only the selected model's rungs for devin-native-ui", () => {
    // WHY: Devin has no --effort flag — effort is a suffix on the model id, and
    // the rungs are per model. swe-2 has no low/xhigh (`swe-2-low` is a different
    // Fusion model), so offering them would compose an id Devin resolves back to
    // the bare family, and the pick would look like it did nothing.
    const conv = { labels: { "omnigent.wrapper": "devin-native-ui" } };
    const catalog = [
      {
        id: "swe-2",
        supportedReasoningEfforts: [
          { reasoningEffort: "medium" },
          { reasoningEffort: "high" },
          { reasoningEffort: "max" },
        ],
      },
    ];
    expect(effortLevelsForConv(conv, catalog, "swe-2")).toEqual(["medium", "high", "max"]);
    // No catalog yet, or a model with no effort dimension: nothing to offer.
    expect(effortLevelsForConv(conv)).toEqual([]);
  });

  it("returns the base three levels for a non-native wrapper", () => {
    // WHY: other wrappers only support low/medium/high; offering xhigh/max
    // would send an effort the harness can't honor.
    expect(effortLevelsForConv({ labels: { "omnigent.wrapper": "codex-native" } })).toEqual([
      "low",
      "medium",
      "high",
    ]);
  });

  it("uses SDK harness ladders only without a wrapper label", () => {
    const catalog = [
      {
        id: "gpt-6",
        supportedReasoningEfforts: [
          { reasoningEffort: "high" },
          { reasoningEffort: "max" },
          { reasoningEffort: "ultra" },
        ],
      },
    ];
    expect(effortLevelsForConv({ labels: {}, harness: "claude-sdk" })).toEqual([
      "low",
      "medium",
      "high",
      "xhigh",
      "max",
    ]);
    expect(effortLevelsForConv({ labels: {}, harness: "codex" }, catalog, "gpt-6")).toEqual([
      "high",
      "max",
      "ultra",
    ]);
    expect(
      effortLevelsForConv(
        { labels: { "omnigent.wrapper": "other" }, harness: "codex" },
        catalog,
        "gpt-6",
      ),
    ).toEqual(["low", "medium", "high"]);
  });

  it("falls back to the base ladder when labels / conv are absent", () => {
    // WHY: a null conv (pre-hydration) or label-less row must fail to the
    // safe base ladder, not crash.
    expect(effortLevelsForConv(null)).toEqual(["low", "medium", "high"]);
    expect(effortLevelsForConv(undefined)).toEqual(["low", "medium", "high"]);
    expect(effortLevelsForConv({ labels: {} })).toEqual(["low", "medium", "high"]);
  });
});

describe("shouldShowModelPicker", () => {
  it("shows the picker for the native wrappers that honor a model override", () => {
    // WHY: the model picker writes a model override the runner injects as
    // --model at launch; claude, codex, and cursor native wrappers all honor
    // it, so the gate is keyed on those exact labels.
    expect(shouldShowModelPicker({ labels: { "omnigent.wrapper": NATIVE } })).toBe(true);
    expect(shouldShowModelPicker({ labels: { "omnigent.wrapper": "codex-native-ui" } })).toBe(true);
    expect(shouldShowModelPicker({ labels: { "omnigent.wrapper": "cursor-native-ui" } })).toBe(
      true,
    );
    // opencode mirrors its live TUI model into model_override (like cursor), so
    // the model indicator surfaces it and reflects in-TUI switches.
    expect(shouldShowModelPicker({ labels: { "omnigent.wrapper": "opencode-native-ui" } })).toBe(
      true,
    );
    // kiro applies the picked model as --model at launch (no in-session mirror).
    expect(shouldShowModelPicker({ labels: { "omnigent.wrapper": "kiro-native-ui" } })).toBe(true);
    // pi injects a live model switch into the running Pi process (via the bridge
    // inbox → setModel) and mirrors in-TUI /model picks back to model_override.
    expect(shouldShowModelPicker({ labels: { "omnigent.wrapper": "pi-native-ui" } })).toBe(true);
    // devin mirrors its live model into model_override (the executor types
    // /model when a routed model changes), like opencode/pi.
    expect(shouldShowModelPicker({ labels: { "omnigent.wrapper": "devin-native-ui" } })).toBe(true);
  });

  it("shows the picker for generic ACP sessions with a curated catalog", () => {
    const catalog = [{ id: "gpt-5.4" }, { id: "claude-fable-5" }];
    expect(shouldShowModelPicker({ labels: {}, harness: "acp" }, catalog)).toBe(true);
    expect(modelPickerKindForConv({ labels: {}, harness: "acp" }, catalog)).toBe("acp");
    expect(modelPickerKindForConv({ labels: {}, harness: "acp" }, [])).toBe("acp");
    expect(modelPickerKindForConv({ labels: {}, harness: "pi" })).toBe("sdk");
    expect(selectedModelForPicker("acp", catalog, "requested", "reported")).toBe("reported");
  });

  it("shows the SDK picker for unlabelled SDK sessions", () => {
    for (const harness of ["claude-sdk", "codex"]) {
      expect(modelPickerKindForConv({ labels: {}, harness })).toBe("sdk");
      expect(shouldShowModelPicker({ labels: {}, harness })).toBe(true);
      expect(modelPickerKindForConv({ labels: {}, harness, inferenceConfigured: true })).toBe(
        "configured",
      );
      expect(
        modelPickerKindForConv({ labels: { "omnigent.wrapper": "other" }, harness }),
      ).toBeNull();
      const child = { labels: {}, harness, parentSessionId: "parent" };
      expect(modelPickerKindForConv(child)).toBe("sdk");
      expect(shouldShowEffortPicker(child, harness === "codex" ? "openai" : "anthropic")).toBe(
        true,
      );
    }
  });

  it("offers ACP model entry with fewer than two models", () => {
    const conv = { labels: {}, harness: "acp" };
    expect(shouldShowModelPicker(conv)).toBe(true);
    expect(shouldShowModelPicker(conv, [])).toBe(true);
    expect(shouldShowModelPicker(conv, [{ id: "gpt-5.4" }])).toBe(true);
  });

  it("keeps an explicit sandbox policy authoritative for SDK and single-model ACP sessions", () => {
    for (const harness of ["claude-sdk", "acp"]) {
      const conv = { labels: {}, harness, inferenceConfigured: true };
      expect(modelPickerKindForConv(conv, [{ id: "private/model" }])).toBe("configured");
      expect(shouldShowModelPicker(conv, [])).toBe(true);
    }
  });

  it("keeps configured SDK sessions on the configured picker without effort controls", () => {
    for (const harness of ["claude-sdk", "codex"]) {
      const conv = { labels: {}, harness, inferenceConfigured: true };
      expect(modelPickerKindForConv(conv)).toBe("configured");
      expect(shouldShowEffortPicker(conv)).toBe(false);
      expect(effortLevelsForConv(conv)).toEqual(["low", "medium", "high"]);
    }
  });

  it("hides the picker for other wrappers and missing labels (fail closed)", () => {
    // A label-less session resolves its wrapper label from the harness
    // (nativeCodingAgentForHarness), so the negative cases pin harnesses that
    // map to no picker family.
    expect(shouldShowModelPicker({ labels: {}, harness: "openai-agents" })).toBe(false);
    expect(shouldShowModelPicker({ labels: {}, harness: "pi" })).toBe(true);
    expect(shouldShowModelPicker({ labels: {}, harness: null })).toBe(false);
    // WHY: a wrapper-looking string is not a resolved harness, and
    // pre-hydration rows still have no capability evidence.
    expect(shouldShowModelPicker({ labels: { "omnigent.wrapper": "codex-native" } })).toBe(false);
    expect(shouldShowModelPicker({ labels: {} })).toBe(false);
    expect(shouldShowModelPicker(null)).toBe(false);
    expect(shouldShowModelPicker(undefined)).toBe(false);
  });
});

describe("shouldShowEffortPicker", () => {
  it("shows effort controls for unlabelled SDK sessions with a declared family only", () => {
    for (const harness of ["claude-sdk", "codex"]) {
      const effortFamily = harness === "codex" ? "openai" : "anthropic";
      expect(shouldShowEffortPicker({ labels: {}, harness })).toBe(false);
      expect(shouldShowEffortPicker({ labels: {}, harness }, effortFamily)).toBe(true);
      expect(shouldShowEffortPicker({ labels: { "omnigent.wrapper": "other" }, harness })).toBe(
        false,
      );
    }
  });
  it("shows effort controls for claude-native sessions", () => {
    expect(shouldShowEffortPicker({ labels: { "omnigent.wrapper": NATIVE } })).toBe(true);
  });

  it("shows effort controls for devin-native (effort is a model-variant suffix)", () => {
    // WHY: Devin has no --effort flag; effort is a model-variant suffix the
    // executor recombines and re-applies via /model, so the in-chat dial is live.
    expect(shouldShowEffortPicker({ labels: { "omnigent.wrapper": "devin-native-ui" } })).toBe(
      true,
    );
  });

  it("hides effort controls for other wrappers and missing labels", () => {
    // WHY: fail-closed — no label / non-native wrapper means no dial.
    expect(shouldShowEffortPicker({ labels: { "omnigent.wrapper": "codex-native" } })).toBe(false);
    expect(shouldShowEffortPicker(null)).toBe(false);
    expect(shouldShowEffortPicker(undefined)).toBe(false);
  });

  it("hides effort controls for cursor-native (model switch only, for now)", () => {
    // WHY: cursor effort lives on the /model picker's per-model "Tab to modify"
    // axis and a model switch resets it to that model's default, so a Web UI
    // dial would silently diverge from the TUI — dropped pending that fix.
    expect(shouldShowEffortPicker({ labels: { "omnigent.wrapper": "cursor-native-ui" } })).toBe(
      false,
    );
  });

  it("hides effort controls for opencode-native (model indicator only)", () => {
    // WHY: opencode surfaces its live model read-only (switching stays in the
    // opencode TUI); there is no Web UI effort dial for it.
    expect(shouldShowEffortPicker({ labels: { "omnigent.wrapper": "opencode-native-ui" } })).toBe(
      false,
    );
  });

  it("hides effort controls for kiro-native (model selection only)", () => {
    // WHY: kiro exposes only launch-time --model selection; its --effort knob is
    // not surfaced in the Web UI (deferred), so no effort dial.
    expect(shouldShowEffortPicker({ labels: { "omnigent.wrapper": "kiro-native-ui" } })).toBe(
      false,
    );
  });
});

describe("label-less native sessions (e.g. created before a harness rename)", () => {
  // The ACP-era Devin rows are the live case: no `omnigent.wrapper` label, while
  // the snapshot reports the canonical harness and the runner already resolves
  // them to native and gives them a pane. Without the harness fallback every
  // label-driven surface reads them as non-native.
  const oldDevin = { labels: {}, harness: "devin-native" };

  it("resolves a label-less devin session to Devin's picker", () => {
    expect(modelPickerKindForConv(oldDevin)).toBe("devin");
  });

  it("gives it Devin's per-model rungs rather than the base ladder", () => {
    const catalog = [
      {
        id: "swe-2",
        supportedReasoningEfforts: [{ reasoningEffort: "high" }, { reasoningEffort: "max" }],
      },
    ];
    expect(effortLevelsForConv(oldDevin, catalog, "swe-2")).toEqual(["high", "max"]);
  });

  it("still covers label-less codex, which this replaced a special case for", () => {
    expect(modelPickerKindForConv({ labels: {}, harness: "codex-native" })).toBe("codex");
  });

  it("does NOT resolve a label-less sub-agent child", () => {
    // A child owns no PTY and takes no input, so a native harness alone must not
    // earn it a picker — the ACP-era children carry no wrapper label either.
    expect(
      modelPickerKindForConv({
        labels: {},
        harness: "devin-native",
        parentSessionId: "conv_parent",
      }),
    ).toBeNull();
  });

  it("keeps an explicit label authoritative over the harness", () => {
    expect(
      modelPickerKindForConv({
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
        harness: "devin-native",
      }),
    ).toBe("claude");
  });

  it("still fails closed for a label-less non-native harness", () => {
    expect(modelPickerKindForConv({ labels: {}, harness: "openai-agents" })).toBeNull();
    expect(shouldShowModelPicker({ labels: {}, harness: "pi" })).toBe(true);
  });
});

it("enables Antigravity model, effort and permission controls", () => {
  const session = {
    labels: { "omnigent.wrapper": "antigravity-native-ui" },
    harness: "antigravity-native",
  };
  expect(modelPickerKindForConv(session)).toBe("antigravity");
  expect(shouldShowModelPicker(session)).toBe(true);
  expect(shouldShowEffortPicker(session)).toBe(true);
  expect(shouldShowPermissionModeControl(session)).toBe(true);
  expect(effortLevelsForConv(session, [{ id: "gpt-oss", efforts: ["medium"] }], "gpt-oss")).toEqual(
    ["medium"],
  );
});

describe("shouldShowEffortPicker for SDK harnesses (declared effort family)", () => {
  it("offers only clearing an existing SDK override when the model has no ladder", () => {
    const models = [{ id: "plain", supportedReasoningEfforts: [] }];
    const session = {
      labels: {},
      harness: "codex",
      modelOverride: "plain",
      reasoningEffort: "ultra",
    };
    expect(shouldShowEffortPicker(session, "codex-native", models)).toBe(true);
    expect(effortLevelsForConv(session, models, "plain", "codex-native")).toEqual([]);
    expect(
      shouldShowEffortPicker({ ...session, reasoningEffort: null }, "codex-native", models),
    ).toBe(false);
    expect(
      shouldShowEffortPicker({ ...session, parentSessionId: "parent" }, "codex-native", models),
    ).toBe(false);
    expect(
      shouldShowEffortPicker({ ...session, inferenceConfigured: true }, "codex-native", models),
    ).toBe(false);
    expect(
      shouldShowEffortPicker(
        { ...session, labels: { "omnigent.closed": "true" } },
        "codex-native",
        models,
      ),
    ).toBe(false);
  });
  it("uses the real Codex SDK family and per-model catalog for both visibility and levels", () => {
    const models = [
      {
        id: "model-a",
        supportedReasoningEfforts: ["none", "minimal", "max", "ultra"].map((reasoningEffort) => ({
          reasoningEffort,
        })),
      },
      { id: "model-b", supportedReasoningEfforts: [{ reasoningEffort: "high" }] },
    ];
    const session = { harness: "codex", labels: {}, modelOverride: "model-a" };
    expect(shouldShowEffortPicker(session, "codex-native", models)).toBe(true);
    expect(
      shouldShowEffortPicker({ ...session, parentSessionId: "parent" }, "codex-native", models),
    ).toBe(false);
    expect(effortLevelsForConv(session, models, "model-a", "codex-native")).toEqual([
      "none",
      "minimal",
      "max",
      "ultra",
    ]);
    expect(effortLevelsForConv(session, models, "model-b", "codex-native")).toEqual(["high"]);
    expect(
      shouldShowEffortPicker({ ...session, modelOverride: "unknown" }, "codex-native", models),
    ).toBe(false);
    expect(shouldShowEffortPicker(session, "codex-native", [])).toBe(false);
    expect(shouldShowEffortPicker({ harness: "antigravity" }, "none", models)).toBe(false);
  });
  it("opens the picker for a label-less claude-sdk / codex session with a family", () => {
    // WHY: the SDK executors already honor the session's reasoning_effort;
    // only the label-only gate kept the control hidden.
    expect(shouldShowEffortPicker({ labels: {}, harness: "claude-sdk" }, "anthropic")).toBe(true);
    expect(shouldShowEffortPicker({ labels: {}, harness: "codex" }, "openai")).toBe(true);
  });

  it("requires an effort family for both parents and children", () => {
    expect(shouldShowEffortPicker({ labels: {}, harness: "claude-sdk" })).toBe(false);
    expect(shouldShowEffortPicker({ labels: {}, harness: "openai-agents" }, "none")).toBe(false);
    expect(
      shouldShowEffortPicker(
        { labels: {}, harness: "claude-sdk", parentSessionId: "parent" },
        "anthropic",
      ),
    ).toBe(true);
  });
});
