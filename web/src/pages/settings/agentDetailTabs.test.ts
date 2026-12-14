import { describe, expect, it } from "vitest";

import { agentDetailInnerCatalogTab, agentDetailTabFor } from "./agentDetailTabs";

const HARNESS_PAGE = {
  detailEntryId: "harness-codex-native-detail",
  tabs: ["limits", "setup", "connections"] as const,
};

const CUSTOM_PAGE = {
  detailEntryId: "custom-agent-detail",
  tabs: ["limits", "config"] as const,
};

describe("agentDetailTabFor", () => {
  it("defaults to the first tab when no hash or query param is set", () => {
    expect(agentDetailTabFor("", new URLSearchParams(), HARNESS_PAGE)).toBe("limits");
    expect(agentDetailTabFor("", new URLSearchParams(), CUSTOM_PAGE)).toBe("limits");
  });

  it("resolves catalog section revealers for credential and terminal access entries", () => {
    expect(
      agentDetailTabFor("#harness-codex-native-credential", new URLSearchParams(), HARNESS_PAGE),
    ).toBe("setup");
    expect(
      agentDetailTabFor(
        "#harness-codex-native-terminal-access",
        new URLSearchParams("tab=limits"),
        HARNESS_PAGE,
      ),
    ).toBe("setup");
  });

  it("resolves inner catalog entries (MCP, plugin, skill) to Prompt & connections", () => {
    expect(agentDetailTabFor("#mcp-servers-codex", new URLSearchParams(), HARNESS_PAGE)).toBe(
      "connections",
    );
    expect(
      agentDetailTabFor("#harness-codex-native-plugin", new URLSearchParams(), HARNESS_PAGE),
    ).toBe("connections");
    expect(
      agentDetailTabFor("#harness-codex-native-skill", new URLSearchParams(), HARNESS_PAGE),
    ).toBe("connections");
  });

  it("maps custom-agent form parts to Configuration", () => {
    expect(
      agentDetailTabFor("#custom-agent-detail:description", new URLSearchParams(), CUSTOM_PAGE),
    ).toBe("config");
    expect(
      agentDetailTabFor(
        "#custom-agent-detail:instructions",
        new URLSearchParams("tab=limits"),
        CUSTOM_PAGE,
      ),
    ).toBe("config");
  });

  it("opens Defaults & limits for its matrix controls despite another selected tab", () => {
    for (const part of ["defaultsMatrix", "contextMatrix", "contextComputer"]) {
      expect(
        agentDetailTabFor(
          `#harness-codex-native-detail:${part}`,
          new URLSearchParams("tab=setup"),
          HARNESS_PAGE,
        ),
      ).toBe("limits");
      expect(
        agentDetailTabFor(
          `#custom-agent-detail:${part}`,
          new URLSearchParams("tab=config"),
          CUSTOM_PAGE,
        ),
      ).toBe("limits");
    }
  });

  it("opens Machine setup for its folder and model controls", () => {
    for (const part of [
      "folderPath",
      "changeFolder",
      "retryFolder",
      "refreshModels",
      "connectModels",
      "copyModelRules",
    ]) {
      expect(
        agentDetailTabFor(
          `#harness-codex-native-detail:${part}`,
          new URLSearchParams("tab=limits"),
          HARNESS_PAGE,
        ),
      ).toBe("setup");
    }
  });

  it("honors explicit ?tab= and legacy ?tab=mcps|skills|plugins", () => {
    expect(agentDetailTabFor("", new URLSearchParams("tab=setup"), HARNESS_PAGE)).toBe("setup");
    expect(agentDetailTabFor("", new URLSearchParams("tab=connections"), HARNESS_PAGE)).toBe(
      "connections",
    );
    expect(agentDetailTabFor("", new URLSearchParams("tab=mcps"), HARNESS_PAGE)).toBe(
      "connections",
    );
    expect(agentDetailTabFor("", new URLSearchParams("tab=plugins"), HARNESS_PAGE)).toBe(
      "connections",
    );
    expect(agentDetailTabFor("", new URLSearchParams("tab=config"), CUSTOM_PAGE)).toBe("config");
    expect(agentDetailInnerCatalogTab(new URLSearchParams("tab=skills"))).toBe("skills");
    expect(agentDetailInnerCatalogTab(new URLSearchParams("tab=setup"))).toBeUndefined();
  });
});
