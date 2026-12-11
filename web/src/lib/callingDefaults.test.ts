import { afterEach, describe, expect, it, vi } from "vitest";
import type * as IdentityModule from "./identity";

const { queuePatchMock } = vi.hoisted(() => ({ queuePatchMock: vi.fn() }));
const { accountFetch, accountFence } = vi.hoisted(() => ({
  accountFetch: vi.fn(),
  accountFence: vi.fn(() => true),
}));
vi.mock("./userPreferencesSync", () => ({ queueUserPreferencePatch: queuePatchMock }));
vi.mock("./identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: accountFetch,
  captureIdentityFence: () => accountFence,
}));

import {
  callingLayerOptions,
  callingPermissionOptions,
  resolveAgentMasterField,
  patchCallingDefaults,
  promoteCallingValueOnAllHosts,
  type CallingDefaultsTable,
  addCallingDefaultEntry,
  readCallingDefaults,
  readCallingLast,
  readCallingLastEnabled,
  resolveProjectInheritedField,
  recordCallingLast,
  removeCallingDefaultEntry,
  setCallingDefaultField,
  saveCallingDefaults,
  writeCallingLastEnabled,
} from "./callingDefaults";
import layeredCasesJson from "./__fixtures__/layeredCases.json?raw";

const layeredCases: {
  permissionCases: {
    name: string;
    master: CallingDefaultsTable;
    host: string;
    harness: string;
    permission_options?: { value: string; label: string; concept: string }[];
    expected: { value: string | null; source: string; level: string | null };
  }[];
} = JSON.parse(layeredCasesJson);

const DEFAULTS_KEY = "omnigent:calling-defaults";
const LAST_KEY = "omnigent:calling-last";

it("commits only the browser-edited leaf after an agent changed a sibling", async () => {
  const before = { desktop: { codex: { model: "old-model", effort: "low" } } };
  const live = { desktop: { codex: { model: "new-model", effort: "low" } } };
  const saved = { desktop: { codex: { model: "new-model", effort: "high" } } };
  accountFetch
    .mockResolvedValueOnce(new Response(JSON.stringify({ settings: live, revision: "live" })))
    .mockResolvedValueOnce(new Response(JSON.stringify({ settings: saved })));
  await saveCallingDefaults(before, { desktop: { codex: { model: "old-model", effort: "high" } } });
  expect(JSON.parse(accountFetch.mock.calls[1][1].body)).toEqual({
    expected_revision: "live",
    patches: [{ host_id: "desktop", harness: "codex", fields: { effort: "high" } }],
  });
  expect(readCallingDefaults()).toEqual(saved);
  accountFetch.mockReset();
});

it("does not apply account changes after the connection switches during the read", async () => {
  accountFence.mockReturnValue(false);
  accountFetch.mockResolvedValueOnce(
    new Response(JSON.stringify({ settings: {}, revision: "old" })),
  );
  await expect(saveCallingDefaults({}, { "*": { codex: { model: "offered" } } })).rejects.toThrow(
    "Account connection changed",
  );
  expect(accountFetch).toHaveBeenCalledTimes(1);
  accountFetch.mockReset();
  accountFence.mockReturnValue(true);
});

describe("shared permission layers", () => {
  it.each(layeredCases.permissionCases)("$name", (testCase) => {
    const options = callingLayerOptions((row) =>
      callingPermissionOptions(row, undefined, testCase.permission_options),
    );
    const resolved = resolveAgentMasterField(
      testCase.master,
      testCase.host,
      testCase.harness,
      "permission",
      undefined,
      options,
    );
    const source = !resolved.source ? "none" : resolved.parent ? "master_native" : "master";
    expect({
      value: resolved.value ?? null,
      source,
      level: resolved.source?.level === "col" ? "host" : (resolved.source?.level ?? null),
    }).toEqual(testCase.expected);
  });
  it("preserves the reserved keys and an explicit Manual permission", () => {
    const table = {
      "*": { "*": { permission: "manual" }, "claude-native": { permission: "default" } },
      desktop: { "*": { permission: "read-only", host_wins: true } },
    };
    localStorage.setItem(DEFAULTS_KEY, JSON.stringify(table));
    expect(readCallingDefaults()).toEqual(table);
  });
  it("promotes one field atomically and restores every affected host with one Undo patch", () => {
    const before: CallingDefaultsTable = {
      desktop: { codex: { model: "first", effort: "high" } },
      server: { codex: { model: "second", permission: "read-only" } },
    };
    const after = promoteCallingValueOnAllHosts(before, "codex", "model", "first");
    patchCallingDefaults(after);
    expect(queuePatchMock).toHaveBeenCalledTimes(1);
    expect(readCallingDefaults()).toEqual({
      "*": { codex: { model: "first" } },
      desktop: { codex: { effort: "high" } },
      server: { codex: { permission: "read-only" } },
    });
    patchCallingDefaults({ ...before, "*": {} });
    expect(readCallingDefaults()).toEqual({ ...before, "*": {} });
  });
});

afterEach(() => {
  localStorage.clear();
  queuePatchMock.mockReset();
  vi.useRealTimers();
});

describe("calling_defaults master table", () => {
  it("preserves opaque ACP effort values that other harnesses reserve for clearing", () => {
    for (const effort of ["default", "off", "deliberate"]) {
      setCallingDefaultField("h1", "acp:neutral", "effort", effort);
      expect(readCallingDefaults().h1["acp:neutral"].effort).toBe(effort);
    }
    setCallingDefaultField("h1", "acp:neutral", "effort", null);
    expect(readCallingDefaults().h1["acp:neutral"].effort).toBeUndefined();
  });
  it("resolves legacy model and SDK Native fallback with their real sources", () => {
    const master = {
      h1: {
        codex: { model: "sdk-master", effort: "medium" },
        "codex-native": { model: "native-master", speed: "fast", permission: "read-only" },
      },
    };
    const config = {
      agent_id: "ag_codex",
      model: "project-wide",
      calling_defaults: {
        h1: { harnesses: { "codex-native": { model: "native-project", effort: "high" } } },
      },
    };
    expect(
      resolveProjectInheritedField(config, master, "h1", "codex", "model", "ag_codex"),
    ).toEqual({ value: "project-wide", source: "project_legacy" });
    expect(resolveProjectInheritedField(config, master, "h1", "codex", "model", "another")).toEqual(
      { value: "sdk-master", source: "master" },
    );
    expect(
      resolveProjectInheritedField(config, master, "h1", "codex", "effort", "another"),
    ).toEqual({ value: "medium", source: "master" });
    expect(
      resolveProjectInheritedField(
        config,
        { h1: { "codex-native": master.h1["codex-native"] } },
        "h1",
        "codex",
        "model",
        "another",
      ),
    ).toEqual({ value: "native-master", source: "master_native" });
    expect(
      resolveProjectInheritedField(config, master, "h1", "codex", "permission", "another"),
    ).toEqual({ value: "read-only", source: "master_native" });
  });
  it("treats a malformed table as empty and drops malformed entries", () => {
    localStorage.setItem(DEFAULTS_KEY, '"nope"');
    expect(readCallingDefaults()).toEqual({});
    localStorage.setItem(
      DEFAULTS_KEY,
      JSON.stringify({ "host-a": { codex: { model: 5 }, "host-b": "bad" } }),
    );
    expect(readCallingDefaults()).toEqual({ "host-a": { codex: {} } });
  });

  it("patches one host key at a time so other hosts survive the shallow merge", () => {
    setCallingDefaultField("host-a", "codex-native", "model", "gpt-6-astra");
    setCallingDefaultField("host-b", "claude-native", "effort", "high");

    expect(queuePatchMock).toHaveBeenNthCalledWith(1, "calling_defaults", {
      "host-a": { "codex-native": { model: "gpt-6-astra" } },
    });
    expect(queuePatchMock).toHaveBeenNthCalledWith(2, "calling_defaults", {
      "host-b": { "claude-native": { effort: "high" } },
    });
    expect(readCallingDefaults()).toEqual({
      "host-a": { "codex-native": { model: "gpt-6-astra" } },
      "host-b": { "claude-native": { effort: "high" } },
    });
  });

  it("clears a field on Default and never stores a clear word", () => {
    setCallingDefaultField("host-a", "codex-native", "model", "gpt-6-astra");
    setCallingDefaultField("host-a", "codex-native", "effort", "high");
    setCallingDefaultField("host-a", "codex-native", "effort", null);
    expect(readCallingDefaults()).toEqual({
      "host-a": { "codex-native": { model: "gpt-6-astra" } },
    });

    setCallingDefaultField("host-a", "codex-native", "effort", "default");
    expect(readCallingDefaults()).toEqual({
      "host-a": { "codex-native": { model: "gpt-6-astra" } },
    });
    const payload = queuePatchMock.mock.calls.at(-1)?.[1];
    expect(JSON.stringify(payload)).not.toContain("default");
  });

  it("preserves speed and permission and clears them independently", () => {
    setCallingDefaultField("host-a", "codex-native", "speed", "fast");
    setCallingDefaultField("host-a", "codex-native", "permission", "approve-for-me");
    expect(readCallingDefaults()).toEqual({
      "host-a": { "codex-native": { speed: "fast", permission: "approve-for-me" } },
    });
    setCallingDefaultField("host-a", "codex-native", "speed", null);
    expect(readCallingDefaults()["host-a"]["codex-native"]).toEqual({
      permission: "approve-for-me",
    });
    setCallingDefaultField("host-a", "codex-native", "permission", null);
    expect(readCallingDefaults()["host-a"]["codex-native"]).toEqual({});
  });

  it("adds and removes a harness row without touching siblings", () => {
    addCallingDefaultEntry("host-a", "codex-native");
    addCallingDefaultEntry("host-a", "claude-native");
    expect(readCallingDefaults()).toEqual({
      "host-a": { "codex-native": {}, "claude-native": {} },
    });

    removeCallingDefaultEntry("host-a", "codex-native");
    expect(readCallingDefaults()).toEqual({ "host-a": { "claude-native": {} } });
    expect(queuePatchMock.mock.calls.at(-1)?.[1]).toEqual({
      "host-a": { "claude-native": {} },
    });
  });
});

describe("calling_last memory", () => {
  it("defaults carry-over to off and patches only enabled on toggle", () => {
    expect(readCallingLastEnabled()).toBe(false);
    writeCallingLastEnabled(true);
    expect(readCallingLastEnabled()).toBe(true);
    expect(queuePatchMock).toHaveBeenLastCalledWith("calling_last", { enabled: true });
    writeCallingLastEnabled(false);
    expect(readCallingLastEnabled()).toBe(false);
  });

  it("records the last agent per project and host without dropping siblings", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-09-28T14:02:00Z"));
    const at = Math.floor(new Date("2026-09-28T14:02:00Z").getTime() / 1000);

    recordCallingLast("p1", "host-a", "ag_codex", { harness: "codex", model: "gpt-6-luna" });
    recordCallingLast("p1", "host-a", "ag_claude", {
      harness: "claude-sdk",
      model: "opus-5-5",
      effort: "xhigh",
    });
    recordCallingLast("p2", "host-a", "ag_codex", { harness: "codex" });

    expect(readCallingLast()).toEqual({
      enabled: false,
      projects: {
        "p:p1": {
          "host-a": {
            last_agent_id: "ag_claude",
            agents: {
              ag_codex: { harness: "codex", model: "gpt-6-luna", at },
              ag_claude: { harness: "claude-sdk", model: "opus-5-5", effort: "xhigh", at },
            },
          },
        },
        "p:p2": {
          "host-a": {
            last_agent_id: "ag_codex",
            agents: { ag_codex: { harness: "codex", at } },
          },
        },
      },
    });
    // The last patch carries only the project key it touched, with every host
    // read from the local cache.
    expect(queuePatchMock).toHaveBeenLastCalledWith("calling_last", {
      "p:p2": {
        "host-a": {
          last_agent_id: "ag_codex",
          agents: { ag_codex: { harness: "codex", at } },
        },
      },
    });
  });

  it("ignores a record with no harness", () => {
    recordCallingLast("p1", "host-a", "ag_codex", { harness: "  " });
    expect(localStorage.getItem(LAST_KEY)).toBeNull();
    expect(queuePatchMock).not.toHaveBeenCalled();
  });
});

it.each([
  ["default", "ask"],
  ["skip", "full"],
])("migrates Antigravity permission default %s", (legacy, tier) => {
  localStorage.setItem(
    DEFAULTS_KEY,
    JSON.stringify({ host_1: { "antigravity-native": { permission: legacy } } }),
  );
  expect(readCallingDefaults()).toEqual({ host_1: { "antigravity-native": { permission: tier } } });
  expect(
    resolveProjectInheritedField(
      {},
      { host_1: { "antigravity-native": { permission: legacy } } },
      "host_1",
      "antigravity-native",
      "permission",
      null,
    ),
  ).toEqual({ value: tier, source: "master" });
});
