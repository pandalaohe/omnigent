import { describe, expect, it } from "vitest";

import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import {
  MAX_TOP_HOST_AGENTS,
  rankHostPickerEntries,
  type RankHostPickerInput,
} from "@/lib/harnessRanking";

function agent(
  name: string,
  harness: string,
  displayName: string,
  extra: Partial<AvailableAgent> = {},
): AvailableAgent {
  return {
    id: `ag_${name}`,
    name,
    display_name: displayName,
    description: null,
    harness,
    skills: [],
    builtin: true,
    ...extra,
  };
}

const claude = agent("claude-native-ui", "claude-native", "Claude Code");
const codex = agent("codex-native-ui", "codex-native", "Codex");
const cursor = agent("cursor-native-ui", "cursor-native", "Cursor");
const opencode = agent("opencode-native-ui", "opencode-native", "OpenCode");
const pi = agent("pi-native-ui", "pi-native", "Pi");
const kiro = agent("kiro-native-ui", "kiro-native", "Kiro");
const goose = agent("goose-native-ui", "goose-native", "Goose");
const qwen = agent("qwen-native-ui", "qwen-native", "Qwen Code");
const agAcp = agent("ag-acp", "ag-acp", "AG ACP", { acpHarness: true });
const agNative = agent("antigravity-native-ui", "antigravity-native", "AG");
const agGenericAcp = agent("acp:ag", "acp:ag", "AG", { acpHarness: true });
const codexSdk = agent("codex-sdk", "codex", "Codex SDK", {
  product_of: "codex",
  integration_mode: "cli-subprocess",
});
const claudeSdk = agent("claude-sdk", "claude-sdk", "Claude SDK", {
  product_of: "claude-sdk",
  integration_mode: "sdk-in-process",
});
const piRpc = agent("pi-rpc", "pi", "Pi", {
  product_of: "pi",
  integration_mode: "cli-subprocess",
});
const polly = agent("polly", "claude-sdk", "Polly");
const debby = agent("debby", "claude-sdk", "Debby");
const upstreamMulti = agent("scout", "claude-sdk", "Scout");

function host(
  configured: Record<string, boolean | string> | null,
  extra: Partial<Host> = {},
): Host {
  return {
    host_id: "host_alpha",
    name: "Alpha Host",
    owner: "dev",
    status: "online",
    configured_harnesses: configured,
    ...extra,
  };
}

function rank(overrides: Partial<RankHostPickerInput> = {}) {
  return rankHostPickerEntries({
    primaryEntries: [claude, codex, cursor, opencode, pi, kiro, codexSdk, claudeSdk],
    multiAgentEntries: [polly, debby],
    host: host({
      "claude-native": true,
      "codex-native": true,
      "cursor-native": true,
      "opencode-native": true,
      "pi-native": true,
      "kiro-native": true,
      codex: true,
      "claude-sdk": true,
    }),
    ...overrides,
  });
}

const names = (entries: readonly AvailableAgent[]) => entries.map((entry) => entry.display_name);

describe("rankHostPickerEntries", () => {
  it("puts the host default first, then most recently used across native and SDK, capped at 6", () => {
    const result = rank({
      defaultAgentId: pi.id,
      recentPickerEntries: [codexSdk.id, opencode.id, claudeSdk.id, codex.id],
    });

    expect(result.top).toHaveLength(MAX_TOP_HOST_AGENTS);
    expect(names(result.top)).toEqual([
      "Pi",
      "Codex SDK",
      "OpenCode",
      "Claude SDK",
      "Codex",
      "Claude Code",
    ]);
    // Installed overflow (> 6) stays first in foldedInstalled before any uninstalled items.
    expect(names(result.foldedInstalled)).toEqual(["Cursor", "Kiro"]);
    expect(result.foldedNotInstalled).toEqual([]);
  });

  it("shows fewer than 6 in the top list when fewer agents are installed and never pads with uninstalled ones", () => {
    const result = rank({
      host: host({
        "claude-native": true,
        "codex-native": true,
        "claude-sdk": true,
        "cursor-native": "binary-missing",
        "opencode-native": false,
        "pi-native": false,
      }),
    });

    expect(names(result.top)).toEqual(["Claude Code", "Codex", "Claude SDK"]);
    expect(result.foldedInstalled).toEqual([]);
    expect(names(result.foldedNotInstalled)).toEqual([
      "OpenCode",
      "Cursor",
      "Pi",
      "Kiro",
      "Codex SDK",
    ]);
    for (const entry of result.foldedNotInstalled) {
      expect(result.statusLabels.get(entry.id)).toBe("Not installed");
    }
  });

  it("orders folded installed overflow before needs-setup and puts not-installed strictly last with labels", () => {
    const result = rank({
      primaryEntries: [claude, codex, cursor, opencode, pi, kiro, goose, qwen, codexSdk],
      host: host({
        "claude-native": true,
        "codex-native": true,
        "cursor-native": true,
        "opencode-native": true,
        "pi-native": true,
        "kiro-native": true,
        "goose-native": true,
        "qwen-native": "needs-auth",
        codex: "binary-missing",
        "claude-sdk": true,
      }),
    });

    expect(result.top).toHaveLength(6);
    expect(names(result.foldedInstalled)).toEqual(["Goose"]);
    expect(names(result.foldedNeedsSetup)).toEqual(["Qwen Code"]);
    expect(result.statusLabels.get(qwen.id)).toBe("Needs auth");
    expect(names(result.foldedNotInstalled)).toEqual(["Codex SDK"]);
    expect(result.statusLabels.get(codexSdk.id)).toBe("Not installed");
  });

  it("marks Windows-unsupported native harnesses as Not on Windows in the not-installed tail", () => {
    const windowsHost = host(
      {
        "claude-native": true,
        "codex-native": true,
        "ag-acp": true,
        codex: true,
        "claude-sdk": true,
        pi: true,
      },
      { platform: "win32" },
    );
    const result = rank({
      primaryEntries: [claude, codex, agAcp, codexSdk, claudeSdk, piRpc],
      host: windowsHost,
    });

    expect(names(result.top)).toEqual(["Pi", "AG ACP", "Codex SDK", "Claude SDK"]);
    expect(names(result.foldedNotInstalled)).toEqual(["Claude Code", "Codex"]);
    expect(result.statusLabels.get(claude.id)).toBe("Not on Windows");
    expect(result.statusLabels.get(codex.id)).toBe("Not on Windows");
  });

  it("surfaces AG once via ag-acp and folds antigravity-native-ui and acp:ag with distinct labels", () => {
    const result = rank({
      primaryEntries: [claude, codex, agAcp, agNative, agGenericAcp],
      host: host({
        "claude-native": true,
        "codex-native": true,
        "ag-acp": true,
        "antigravity-native": true,
        "acp:ag": true,
        "claude-sdk": true,
      }),
      recentPickerEntries: [agAcp.id],
    });

    expect(names(result.top)).toEqual(["AG ACP", "Claude Code", "Codex"]);
    expect(result.top.some((entry) => entry.id === agNative.id)).toBe(false);
    expect(result.top.some((entry) => entry.id === agGenericAcp.id)).toBe(false);

    expect(result.foldedInstalled.map((entry) => entry.id)).toEqual([agNative.id, agGenericAcp.id]);
    expect(result.displayLabels.get(agNative.id)).toBe("AG (Native)");
    expect(result.displayLabels.get(agGenericAcp.id)).toBe("AG (acp:ag)");
  });

  it("folds uninstalled secondary AG entries into foldedNotInstalled with distinguishing labels", () => {
    const result = rank({
      primaryEntries: [claude, agAcp, agNative, agGenericAcp],
      host: host(
        {
          "claude-native": true,
          "ag-acp": true,
          "antigravity-native": true,
          "acp:ag": false,
          "claude-sdk": true,
        },
        { platform: "win32" },
      ),
    });

    expect(names(result.top)).toEqual(["AG ACP"]);
    expect(result.foldedNotInstalled.map((entry) => entry.id)).toContain(agNative.id);
    expect(result.foldedNotInstalled.map((entry) => entry.id)).toContain(agGenericAcp.id);
    expect(result.displayLabels.get(agNative.id)).toBe("AG (Native)");
    expect(result.displayLabels.get(agGenericAcp.id)).toBe("AG (acp:ag)");
    expect(result.statusLabels.get(agNative.id)).toBe("Not on Windows");
    expect(result.statusLabels.get(agGenericAcp.id)).toBe("Not installed");
  });

  it("keeps installed multi-agent entries (Debby, Polly, and upstream additions) in their own section and folds uninstalled ones", () => {
    const ready = rank({
      primaryEntries: [claude, codex],
      multiAgentEntries: [polly, debby, upstreamMulti],
      host: host({
        "claude-native": true,
        "codex-native": true,
        "claude-sdk": true,
      }),
    });

    expect(names(ready.top)).toEqual(["Claude Code", "Codex"]);
    expect(names(ready.multiAgent)).toEqual(["Polly", "Debby", "Scout"]);
    expect(ready.foldedNotInstalled).toEqual([]);

    const missingSdk = rank({
      primaryEntries: [claude, codex],
      multiAgentEntries: [polly, debby],
      host: host({
        "claude-native": true,
        "codex-native": true,
        "claude-sdk": false,
      }),
    });

    expect(missingSdk.multiAgent).toEqual([]);
    expect(names(missingSdk.foldedNotInstalled)).toEqual(["Polly", "Debby"]);
    expect(missingSdk.statusLabels.get(polly.id)).toBe("Not installed");
  });

  it("falls back to callingLast timestamps ahead of legacy recentHarnesses and recentSdkHarnesses", () => {
    const result = rank({
      primaryEntries: [claude, codex, pi, opencode, codexSdk],
      recentHarnesses: ["native-pi"],
      recentSdkHarnesses: ["codex"],
      callingLastAtByAgentId: new Map([[opencode.id, 1_700_000_500]]),
    });

    expect(names(result.top)).toEqual(["OpenCode", "Pi", "Codex SDK", "Claude Code", "Codex"]);
  });

  it("keeps unconfirmed hosts out of the installed top list until readiness is reported", () => {
    const result = rank({
      primaryEntries: [claude, codex, opencode],
      multiAgentEntries: [polly],
      host: host(null),
    });

    expect(result.top).toEqual([]);
    expect(result.multiAgent).toEqual([]);
    expect(names(result.foldedNeedsSetup)).toEqual(["Claude Code", "Codex", "OpenCode", "Polly"]);
    expect(result.statusLabels.get(claude.id)).toBe("Status unknown");
    expect(result.foldedNotInstalled).toEqual([]);
  });

  it("keeps secondary AG variants folded and distinctly labelled even when ag-acp is absent", () => {
    const result = rank({
      primaryEntries: [claude, agNative, agGenericAcp],
      host: host({
        "claude-native": true,
        "antigravity-native": true,
        "acp:ag": true,
      }),
    });

    expect(names(result.top)).toEqual(["Claude Code"]);
    expect(result.foldedInstalled.map((entry) => entry.id)).toEqual([agNative.id, agGenericAcp.id]);
    expect(result.displayLabels.get(agNative.id)).toBe("AG (Native)");
    expect(result.displayLabels.get(agGenericAcp.id)).toBe("AG (acp:ag)");
  });

  it("classifies omitted keys on an offline host as Status unknown rather than Not installed", () => {
    const result = rank({
      primaryEntries: [claude, codex, opencode],
      multiAgentEntries: [],
      host: host({ "claude-native": true, "codex-native": false }, { status: "offline" }),
    });

    expect(names(result.top)).toEqual(["Claude Code"]);
    expect(names(result.foldedNeedsSetup)).toEqual(["OpenCode"]);
    expect(result.statusLabels.get(opencode.id)).toBe("Status unknown");
    expect(names(result.foldedNotInstalled)).toEqual(["Codex"]);
    expect(result.statusLabels.get(codex.id)).toBe("Not installed");
  });

  it("keeps a selected unconfirmed entry separate from confirmed top-6 slots and never promotes secondary AG", () => {
    const result = rank({
      primaryEntries: [claude, codex, cursor, opencode, pi, kiro, agGenericAcp],
      multiAgentEntries: [],
      host: host(null),
      selectedId: agGenericAcp.id,
    });

    expect(result.top).toEqual([]);
    expect(result.foldedNeedsSetup.map((entry) => entry.id)).toContain(agGenericAcp.id);
    expect(result.displayLabels.get(agGenericAcp.id)).toBe("AG (acp:ag)");
  });

  it("tracks hidOffered in a single pass when per-entry hides omit offered agents", () => {
    const result = rank({
      primaryEntries: [claude, codex],
      multiAgentEntries: [],
      host: host({ "claude-native": true, "codex-native": true }),
      hiddenAgentNames: new Set(["claude-native-ui", "codex-native-ui"]),
      selectedId: null,
    });

    expect(result.top).toEqual([]);
    expect(result.hidOffered).toBe(true);
  });

  it("keeps hideUnconfigured omitting not-installed rows except the currently selected one", () => {
    const partialHost = host({
      "claude-native": true,
      "codex-native": false,
      "claude-sdk": true,
    });
    const hidden = rank({
      primaryEntries: [claude, codex],
      multiAgentEntries: [polly],
      host: partialHost,
      hideUnconfigured: true,
    });
    expect(hidden.foldedNotInstalled).toEqual([]);

    const selected = rank({
      primaryEntries: [claude, codex],
      multiAgentEntries: [polly],
      host: partialHost,
      hideUnconfigured: true,
      selectedId: codex.id,
    });
    expect(names(selected.foldedNotInstalled)).toEqual(["Codex"]);
  });

  it("keeps needs-auth in-process SDK agents selectable in New Chat even with hideUnconfigured", () => {
    const customSdk = agent("custom-sdk", "claude-sdk", "Custom SDK", {
      integration_mode: "sdk-in-process",
      builtin: false,
    });
    const result = rank({
      primaryEntries: [customSdk],
      multiAgentEntries: [],
      host: host({ "claude-sdk": "needs-auth" }),
      hideUnconfigured: true,
    });
    expect(result.top.map((entry) => entry.id)).toEqual([customSdk.id]);
    expect(result.foldedNotInstalled).toEqual([]);
    expect(result.statusLabels.get(customSdk.id)).toBeUndefined();
  });
});
