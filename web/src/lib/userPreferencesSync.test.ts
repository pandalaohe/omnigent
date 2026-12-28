import { execFileSync } from "node:child_process";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { applyImportedSettings } from "./settingsPortability";
import * as usagePatchModule from "./usagePreferencePatch";
import * as keyboardChangesModule from "./terminalKeyboardChanges";
import * as terminalBarModule from "./terminalKeyBar";
import * as uuidModule from "./randomUUID";

import {
  collectLocalUserPreferences,
  getPromptSnippetsStorageKey,
  getUserPreferencesScopeKey,
  initializeUserPreferencesSync,
  isPromptSnippetsScopeDeactivated,
  isUserPreferenceNamespaceDirty,
  readLegacyCallingDefaultsDrafts,
  queueUserPreferencePatch,
  queueAcknowledgedUserPreferencePatch,
  deactivateUserPreferencesSync,
  refreshUserPreferencesFromServer,
  resetUserPreferencesSyncForTests,
  USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT,
  USER_PREFERENCES_PATCH_REJECTED_EVENT,
  USER_PREFERENCES_DIRTY_KEY,
  LEGACY_BOARD_DISPLAY_KEY,
  LEGACY_BOARD_ROUTE_VIEW_KEY,
  TASK_BOARD_STORAGE_KEY,
  TASK_BOARD_PREFERENCES_EVENT,
  TASK_BOARD_LEGACY_IMPORTED_KEY,
  TASK_BOARD_EDIT_QUEUE_KEY,
} from "./userPreferencesSync";
import {
  readApprovalTimeoutPreferences,
  writeApprovalTimeoutPreferences,
} from "./approvalTimeoutPreferences";
import {
  addFavorite,
  readFileBrowserPreferences,
  writeViewingMarkerMode,
} from "./fileBrowserPreferences";
import { patchHostBadge, readHostBadgePreferences } from "./hostBadgePreferences";
import { patchHostColor, readHostColorPreferences } from "./hostColorPreferences";
import {
  KEEP_WARM_DEFAULTS,
  KEEP_WARM_STORAGE_KEY,
  writeKeepWarmPreferences,
} from "./keepWarmPreferences";
import { readAlwaysUseWorktree, writeAlwaysUseWorktree } from "./worktreeDefaultPreferences";
import {
  canonicalTerminalFields,
  defaultTerminalBar,
  legacyFingerprint,
  projectLegacy,
} from "./terminalKeyBar";
import { resolveTerminalKeys, writeTerminalKeyPreferences } from "./terminalKeys";
import type { TerminalKeyboardChange } from "./terminalKeyboardChanges";
import {
  readTerminalKeyboardPreferences,
  writeTerminalKeyboardChange,
  writeTerminalKeyboardPreferences,
  type TerminalKeyboardPreferences,
} from "./terminalKeyboardPreferences";
import {
  createPromptSnippet,
  PROMPT_SNIPPETS_CHANGED_EVENT,
  PROMPT_SNIPPETS_STORAGE_KEY,
  readPromptSnippetPreferences,
  subscribePromptSnippetSyncRejection,
  type PromptSnippetSyncRejection,
} from "./promptSnippetPreferences";
import {
  readKeyboardShortcutPreferences,
  resetShortcutPreference,
} from "./keyboardShortcutPreferences";
import {
  readMobileAssistantPreferences,
  writeMobileAssistantPreferences,
} from "./mobileAssistantPreferences";
import {
  MOBILE_MENU_PINS_STORAGE_KEY,
  readMobileMenuPinsPreferences,
  toggleMobileMenuPin,
} from "./mobileMenuPinPreferences";
import {
  DEFAULT_USAGE_CONTEXT_PREFERENCES,
  editUsageBoardArrangement,
  readUsageContextPreferences,
  writeUsageContextPreferences,
} from "./usageContextPreferences";

const LEGACY_PREFERENCE_SYNC_SHA = "ac87ae93a8fc96a1fde0f89d15ba74de982f3c5a";

beforeEach(() => {
  localStorage.clear();
  resetUserPreferencesSyncForTests();
  vi.useRealTimers();
});

describe("session collaboration field patches", () => {
  it("does not apply a stale refresh after an acknowledged reach write", async () => {
    vi.useFakeTimers();
    const initial = { childPeerReach: "owner", crossTreeInitiator: "both" };
    const confirmed = { childPeerReach: "tree", crossTreeInitiator: "child" };
    let finishRefresh!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          finishRefresh = resolve;
        }),
      )
      .mockResolvedValueOnce(Response.json({ version: 1, settings: { session_collab: confirmed } }))
      .mockResolvedValue(
        Response.json({
          user_id: "alice",
          preferences: { version: 1, settings: { session_collab: confirmed } },
        }),
      );
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: initial } },
      fetcher,
      "alice",
    );
    const refresh = refreshUserPreferencesFromServer();
    const save = queueAcknowledgedUserPreferencePatch("session_collab", confirmed);
    await vi.advanceTimersByTimeAsync(251);
    await save;
    finishRefresh(
      Response.json({
        user_id: "alice",
        preferences: { version: 1, settings: { session_collab: initial } },
      }),
    );
    await refresh;
    expect(JSON.parse(localStorage.getItem("omnigent:session-collab")!)).toEqual(confirmed);
  });

  it("isolates new operations from old dirty slots and imports an older pending delta", async () => {
    vi.useFakeTimers();
    localStorage.setItem(
      USER_PREFERENCES_DIRTY_KEY,
      JSON.stringify({ "__default__:alice": ["session_collab"] }),
    );
    localStorage.setItem(
      "omnigent:user-preferences-dirty-values",
      JSON.stringify({ "__default__:alice": { session_collab: { childCap: 3 } } }),
    );
    const confirmed = { childCap: 3, childPeerReach: "tree" };
    const fetcher = vi
      .fn()
      .mockResolvedValue(Response.json({ version: 1, settings: { session_collab: confirmed } }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    queueUserPreferencePatch("session_collab", { childPeerReach: "tree" });
    expect(
      JSON.parse(localStorage.getItem("omnigent:user-preferences-dirty-values") ?? "{}")[
        "__default__:alice"
      ]?.session_collab,
    ).toBeUndefined();
    expect(localStorage.getItem("omnigent:session-collab-edit-queue")).toContain("childCap");
    await vi.advanceTimersByTimeAsync(251);
    expect(JSON.parse(fetcher.mock.calls[0][1].body).value).toEqual(confirmed);
  });

  it.each(["offline", "rollout"])(
    "retains ordinary edits on %s while rolling back reach",
    async (failure) => {
      vi.useFakeTimers();
      const initial = { childPeerReach: "owner", childCap: 1 };
      const confirmed = { childPeerReach: "owner", childCap: 3 };
      const fetcher = vi
        .fn()
        .mockImplementationOnce(async () => {
          if (failure === "offline") throw new Error("offline");
          return new Response(null, { status: 409 });
        })
        .mockImplementation(async (url: string) =>
          Response.json(
            url === "/v1/me"
              ? {
                  user_id: "alice",
                  preferences: { version: 1, settings: { session_collab: initial } },
                }
              : { version: 1, settings: { session_collab: confirmed } },
          ),
        );
      await initializeUserPreferencesSync(
        { version: 1, settings: { session_collab: initial } },
        fetcher,
        "alice",
      );
      const rejectedNamespace = vi.fn();
      window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejectedNamespace);
      const ordinary =
        failure === "rollout"
          ? queueAcknowledgedUserPreferencePatch("session_collab", { childCap: 3 })
          : queueUserPreferencePatch("session_collab", { childCap: 3 });
      const reach = queueAcknowledgedUserPreferencePatch("session_collab", {
        childPeerReach: "tree",
      });
      const rejected = expect(reach).rejects.toThrow();
      await vi.advanceTimersByTimeAsync(251);
      await rejected;
      window.removeEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejectedNamespace);
      if (failure === "rollout") expect(rejectedNamespace).not.toHaveBeenCalled();
      expect(JSON.parse(localStorage.getItem("omnigent:session-collab")!)).toEqual(confirmed);
      expect(localStorage.getItem("omnigent:session-collab-edit-queue")).toContain("childCap");
      await vi.advanceTimersByTimeAsync(1001);
      await ordinary;
      const patchCalls = fetcher.mock.calls.filter(
        ([url]) => url === "/v1/me/preferences/session_collab",
      );
      expect(JSON.parse(patchCalls.at(-1)![1]!.body as string).value).toEqual({ childCap: 3 });
      expect(localStorage.getItem("omnigent:session-collab-edit-queue")).toBeNull();
    },
  );
  it("refreshes before acknowledging a response without a canonical envelope", async () => {
    vi.useFakeTimers();
    const confirmed = { childPeerReach: "tree", crossTreeInitiator: "both" };
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 200 }))
      .mockResolvedValueOnce(
        Response.json({
          user_id: "alice",
          preferences: { version: 1, settings: { session_collab: confirmed } },
        }),
      );
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    const saving = queueAcknowledgedUserPreferencePatch("session_collab", {
      childPeerReach: "tree",
    });
    await vi.advanceTimersByTimeAsync(251);
    await saving;
    expect(fetcher.mock.calls[1][0]).toBe("/v1/me");
    expect(JSON.parse(localStorage.getItem("omnigent:session-collab")!)).toEqual(confirmed);
  });

  it("ignores an old account's delayed patch response", async () => {
    vi.useFakeTimers();
    let resolveOld!: (response: Response) => void;
    const fetcher = vi.fn().mockReturnValue(
      new Promise<Response>((resolve) => {
        resolveOld = resolve;
      }),
    );
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    const oldSave = queueAcknowledgedUserPreferencePatch("session_collab", {
      childPeerReach: "tree",
    });
    const rejected = expect(oldSave).rejects.toThrow("account or server changed");
    await vi.advanceTimersByTimeAsync(251);
    const bob = { childPeerReach: "none", crossTreeInitiator: "child" };
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: bob } },
      vi.fn(),
      "bob",
    );
    resolveOld(
      Response.json({ version: 1, settings: { session_collab: { childPeerReach: "tree" } } }),
    );
    await Promise.resolve();
    await rejected;
    expect(JSON.parse(localStorage.getItem("omnigent:session-collab")!)).toEqual(bob);
  });
  it("orders reset between object patches and retains protected values", async () => {
    vi.useFakeTimers();
    const initial = {
      enabled: false,
      childPeerReach: "tree",
      crossTreeInitiator: "both",
      sessionChoice: { mode: "x" },
      relayDepthMax: 8,
    };
    const afterReset = {
      enabled: false,
      childPeerReach: "tree",
      crossTreeInitiator: "both",
      sessionChoice: { mode: "x" },
    };
    const final = { ...afterReset, childPeerReach: "project" };
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(
        Response.json({ version: 1, settings: { session_collab: afterReset } }),
      )
      .mockResolvedValueOnce(Response.json({ version: 1, settings: { session_collab: final } }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: initial } },
      fetcher,
      "alice",
    );
    queueUserPreferencePatch("session_collab", null);
    queueUserPreferencePatch("session_collab", { childPeerReach: "project" });
    await vi.advanceTimersByTimeAsync(600);
    expect(fetcher.mock.calls.map((call) => JSON.parse(call[1].body).value)).toEqual([
      null,
      { childPeerReach: "project" },
    ]);
    expect(JSON.parse(localStorage.getItem("omnigent:session-collab")!)).toEqual(final);
  });

  it("keeps a later generation with the same value after an earlier rejection", async () => {
    vi.useFakeTimers();
    let rejectFirst!: (response: Response) => void;
    const initial = { childPeerReach: "owner", crossTreeInitiator: "both" };
    const confirmed = { ...initial, childPeerReach: "tree" };
    const fetcher = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          rejectFirst = resolve;
        }),
      )
      .mockResolvedValueOnce(
        Response.json({ version: 1, settings: { session_collab: confirmed } }),
      );
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: initial } },
      fetcher,
      "alice",
    );
    const first = queueAcknowledgedUserPreferencePatch("session_collab", {
      childPeerReach: "tree",
    });
    const rejected = expect(first).rejects.toThrow();
    await vi.advanceTimersByTimeAsync(251);
    const second = queueAcknowledgedUserPreferencePatch("session_collab", {
      childPeerReach: "tree",
    });
    rejectFirst(Response.json({ detail: "invalid" }, { status: 422 }));
    await vi.advanceTimersByTimeAsync(251);
    await rejected;
    await second;
    expect(JSON.parse(localStorage.getItem("omnigent:session-collab")!)).toEqual(confirmed);
  });
  it("coalesces separate reach edits and applies the canonical response", async () => {
    vi.useFakeTimers();
    const initial = {
      enabled: false,
      childPeerReach: "owner",
      crossTreeInitiator: "both",
      sessionChoice: { mode: "x" },
    };
    const confirmed = { ...initial, childPeerReach: "tree", crossTreeInitiator: "child" };
    const fetcher = vi
      .fn()
      .mockResolvedValue(Response.json({ version: 1, settings: { session_collab: confirmed } }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: initial } },
      fetcher,
      "alice",
    );
    queueUserPreferencePatch("session_collab", { childPeerReach: "tree" });
    queueUserPreferencePatch("session_collab", { crossTreeInitiator: "child" });
    await vi.advanceTimersByTimeAsync(251);
    expect(JSON.parse(fetcher.mock.calls[0][1].body).value).toEqual({
      childPeerReach: "tree",
      crossTreeInitiator: "child",
    });
    expect(JSON.parse(localStorage.getItem("omnigent:session-collab")!)).toEqual(confirmed);
  });

  it("restores the confirmed value when the server rejects a reach edit", async () => {
    vi.useFakeTimers();
    const initial = { enabled: false, childPeerReach: "tree", crossTreeInitiator: "both" };
    const fetcher = vi
      .fn()
      .mockResolvedValue(Response.json({ detail: "invalid" }, { status: 422 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: initial } },
      fetcher,
      "alice",
    );
    const saving = queueAcknowledgedUserPreferencePatch("session_collab", {
      childPeerReach: "owner",
    });
    const rejected = expect(saving).rejects.toThrow();
    await vi.advanceTimersByTimeAsync(251);
    await rejected;
    expect(JSON.parse(localStorage.getItem("omnigent:session-collab")!)).toEqual(initial);
  });
});

it("imports board preferences and pins once and hydrates another device's changes", async () => {
  vi.useFakeTimers();
  const display = JSON.stringify({ defaultMode: "order", defaultView: "routes", palette: "omni" });
  const routes = JSON.stringify({ pins: { groups: ["group-1"], tasks: ["task-1"] }, scope: "all" });
  localStorage.setItem(LEGACY_BOARD_DISPLAY_KEY, display);
  localStorage.setItem(LEGACY_BOARD_ROUTE_VIEW_KEY, routes);
  const migrated = {
    defaultMode: "group",
    defaultView: "routes",
    palette: "omni",
    pins: { groups: ["group-1"], tasks: ["task-1"] },
    routeScope: "all",
  };
  const updated = { ...migrated, doneMin: 4, hostAliases: { host1: "lab" } };
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ version: 1, settings: { task_board: migrated } }))
    .mockResolvedValueOnce(
      Response.json({
        user_id: "owner",
        preferences: { version: 1, settings: { task_board: updated } },
      }),
    );
  await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "owner");
  await vi.advanceTimersByTimeAsync(250);
  expect(fetcher.mock.calls[0][0]).toBe("/v1/me/preferences/task_board");
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({
    value: {},
    task_board_import: migrated,
  });
  const notified = vi.fn();
  window.addEventListener(TASK_BOARD_PREFERENCES_EVENT, notified, { once: true });
  await refreshUserPreferencesFromServer();
  expect(notified).toHaveBeenCalledOnce();
  expect(JSON.parse(localStorage.getItem(TASK_BOARD_STORAGE_KEY)!)).toEqual(updated);
  expect(localStorage.getItem(LEGACY_BOARD_DISPLAY_KEY)).toBe(display);
  expect(localStorage.getItem(LEGACY_BOARD_ROUTE_VIEW_KEY)).toBe(routes);
  await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "other");
  await vi.advanceTimersByTimeAsync(250);
  expect(localStorage.getItem(TASK_BOARD_STORAGE_KEY)).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("keeps another device's board fields and rebases an edit queued during a patch", async () => {
  vi.useFakeTimers();
  let finish!: (response: Response) => void;
  const first = new Promise<Response>((resolve) => {
    finish = resolve;
  });
  const remote = { hostAliases: { host1: "lab" }, doneMin: 4 };
  const fetcher = vi
    .fn()
    .mockReturnValueOnce(first)
    .mockResolvedValueOnce(
      Response.json({
        version: 1,
        settings: { task_board: { ...remote, doneDays: 5, replyTier: true } },
      }),
    );
  await initializeUserPreferencesSync(
    { version: 1, settings: { task_board: { doneMin: 4 } } },
    fetcher,
    "owner",
  );
  queueUserPreferencePatch("task_board", { doneDays: 5 });
  await vi.advanceTimersByTimeAsync(250);
  queueUserPreferencePatch("task_board", { replyTier: true });
  finish(Response.json({ version: 1, settings: { task_board: { ...remote, doneDays: 5 } } }));
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher.mock.calls.map(([, request]) => JSON.parse(request.body))).toEqual([
    { value: { doneDays: 5 } },
    { value: { replyTier: true } },
  ]);
  expect(JSON.parse(localStorage.getItem(TASK_BOARD_STORAGE_KEY)!)).toEqual({
    ...remote,
    doneDays: 5,
    replyTier: true,
  });
});

it("imports through a partial namespace and waits for acknowledgement before marking it complete", async () => {
  vi.useFakeTimers();
  localStorage.setItem(LEGACY_BOARD_DISPLAY_KEY, JSON.stringify({ theme: "light" }));
  const pins = { groups: [], tasks: ["task-1"] };
  localStorage.setItem(LEGACY_BOARD_ROUTE_VIEW_KEY, JSON.stringify({ pins }));
  let finish!: (response: Response) => void;
  const fetcher = vi.fn().mockImplementation(
    () =>
      new Promise<Response>((resolve) => {
        finish = resolve;
      }),
  );
  const settings = { replyTier: true, theme: "dark" };
  await initializeUserPreferencesSync(
    { version: 1, settings: { task_board: settings } },
    fetcher,
    "owner",
  );
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({
    value: {},
    task_board_import: { theme: "light", pins },
  });
  expect(localStorage.getItem(TASK_BOARD_LEGACY_IMPORTED_KEY)).toBeNull();
  finish(Response.json({ version: 1, settings: { task_board: { ...settings, pins } } }));
  await vi.advanceTimersByTimeAsync(1);
  expect(localStorage.getItem(TASK_BOARD_LEGACY_IMPORTED_KEY)).not.toBeNull();
  expect(JSON.parse(localStorage.getItem(TASK_BOARD_STORAGE_KEY)!)).toEqual({ ...settings, pins });
});

it("does not replay the board cache when another tab acknowledged the explicit edit", async () => {
  vi.useFakeTimers();
  let finish!: (response: Response) => void;
  const fetcher = vi.fn().mockImplementation(
    () =>
      new Promise<Response>((resolve) => {
        finish = resolve;
      }),
  );
  await initializeUserPreferencesSync(
    { version: 1, settings: { task_board: { theme: "light" } } },
    fetcher,
    "owner",
  );
  queueUserPreferencePatch("task_board", { replyTier: true });
  await vi.advanceTimersByTimeAsync(251);
  localStorage.removeItem(USER_PREFERENCES_DIRTY_KEY);
  localStorage.removeItem("omnigent:user-preferences-dirty-values");
  localStorage.removeItem(TASK_BOARD_EDIT_QUEUE_KEY);
  localStorage.setItem(TASK_BOARD_STORAGE_KEY, JSON.stringify({ theme: "light", replyTier: true }));
  finish(
    Response.json({ version: 1, settings: { task_board: { theme: "dark", replyTier: true } } }),
  );
  await vi.advanceTimersByTimeAsync(1001);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(JSON.parse(localStorage.getItem(TASK_BOARD_STORAGE_KEY)!)).toEqual({
    theme: "dark",
    replyTier: true,
  });
});

it("sends import candidates even if the earlier server snapshot already has them", async () => {
  vi.useFakeTimers();
  localStorage.setItem(LEGACY_BOARD_DISPLAY_KEY, JSON.stringify({ theme: "light" }));
  const settings = { version: 1, settings: { task_board: { theme: "dark" } } };
  const fetcher = vi.fn().mockResolvedValue(Response.json(settings));
  await initializeUserPreferencesSync(settings, fetcher, "owner");
  expect(localStorage.getItem(TASK_BOARD_LEGACY_IMPORTED_KEY)).toBeNull();
  await vi.advanceTimersByTimeAsync(251);
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({
    value: {},
    task_board_import: { theme: "light" },
  });
  expect(localStorage.getItem(TASK_BOARD_LEGACY_IMPORTED_KEY)).not.toBeNull();
});

it("imports a same-scope device-only board cache with the legacy candidates", async () => {
  vi.useFakeTimers();
  localStorage.setItem("omnigent:user-preferences-owner", "server-a:owner");
  localStorage.setItem(TASK_BOARD_STORAGE_KEY, JSON.stringify({ doneMin: 6 }));
  localStorage.setItem(LEGACY_BOARD_DISPLAY_KEY, JSON.stringify({ theme: "dark" }));
  const server = { version: 1, settings: { task_board: { replyTier: true } } };
  const fetch = vi.fn().mockResolvedValue(
    Response.json({
      version: 1,
      settings: { task_board: { replyTier: true, doneMin: 6, theme: "dark" } },
    }),
  );
  await initializeUserPreferencesSync(server, fetch, "owner", "server-a");
  await vi.advanceTimersByTimeAsync(251);
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
    value: {},
    task_board_import: { doneMin: 6, theme: "dark" },
  });
});

it.each([
  [{ replyTier: true }, { value: { replyTier: true } }],
  [{ hostAliases: { first: "desk" } }, { value: {}, task_board_host_aliases: { first: "desk" } }],
])(
  "keeps a distinct identical task-board edit after a delayed acknowledgement (%o)",
  async (edit, request) => {
    vi.useFakeTimers();
    const server = { version: 1, settings: { task_board: {} } };
    let finish!: (response: Response) => void;
    const fetch = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            finish = resolve;
          }),
      )
      .mockResolvedValueOnce(Response.json({ version: 1, settings: { task_board: edit } }));
    await initializeUserPreferencesSync(server, fetch, "owner");
    queueUserPreferencePatch("task_board", edit);
    await vi.advanceTimersByTimeAsync(251);
    queueUserPreferencePatch("task_board", edit);
    finish(Response.json({ version: 1, settings: { task_board: edit } }));
    await vi.advanceTimersByTimeAsync(251);
    expect(fetch.mock.calls.map(([, init]) => JSON.parse(init.body))).toEqual([request, request]);
  },
);

it("keeps disconnected edits on the tab's confirmed scope when another tab changes accounts", async () => {
  vi.useFakeTimers();
  const server = { version: 1, settings: { task_board: { doneMin: 3 } } };
  const fetcher = vi.fn().mockResolvedValue(Response.json(server));
  await initializeUserPreferencesSync(server, fetcher, "first", "server-a");
  deactivateUserPreferencesSync();
  localStorage.setItem("omnigent:user-preferences-owner", "server-b:second");
  localStorage.setItem(TASK_BOARD_STORAGE_KEY, JSON.stringify({ doneMin: 10 }));
  queueUserPreferencePatch("task_board", { doneMin: 6 });
  expect(JSON.parse(localStorage.getItem(TASK_BOARD_STORAGE_KEY)!)).toEqual({ doneMin: 10 });
  await initializeUserPreferencesSync(server, fetcher, "second", "server-b");
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({
    value: {},
    task_board_import: { doneMin: 10 },
  });
  await initializeUserPreferencesSync(server, fetcher, "first", "server-a");
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({ value: { doneMin: 6 } });
});

it("retains board edits through a 401 and replays them when the same account reconnects", async () => {
  vi.useFakeTimers();
  const server = { version: 1, settings: { task_board: { replyTier: false } } };
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(new Response(null, { status: 401 }))
    .mockResolvedValueOnce(
      Response.json({ version: 1, settings: { task_board: { replyTier: true } } }),
    );
  await initializeUserPreferencesSync(server, fetcher, "owner");
  queueUserPreferencePatch("task_board", { replyTier: true });
  await vi.advanceTimersByTimeAsync(10000);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(isUserPreferenceNamespaceDirty("task_board")).toBe(true);
  deactivateUserPreferencesSync();
  await initializeUserPreferencesSync(server, fetcher, "owner");
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({ value: { replyTier: true } });
  expect(isUserPreferenceNamespaceDirty("task_board")).toBe(false);
});

it("replays board edits after a same-account refresh recovers from a 401", async () => {
  vi.useFakeTimers();
  const server = { version: 1, settings: { task_board: { replyTier: false } } };
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(new Response(null, { status: 401 }))
    .mockResolvedValueOnce(Response.json({ user_id: "owner", preferences: server }))
    .mockResolvedValueOnce(
      Response.json({ version: 1, settings: { task_board: { replyTier: true } } }),
    );
  await initializeUserPreferencesSync(server, fetcher, "owner");
  queueUserPreferencePatch("task_board", { replyTier: true });
  await vi.advanceTimersByTimeAsync(251);
  await refreshUserPreferencesFromServer();
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
    "/v1/me/preferences/task_board",
    "/v1/me",
    "/v1/me/preferences/task_board",
  ]);
  expect(JSON.parse(fetcher.mock.calls[2][1].body)).toEqual({ value: { replyTier: true } });
  expect(isUserPreferenceNamespaceDirty("task_board")).toBe(false);
});

it.skipIf(process.env.OMNIGENT_TEST_LEGACY_PREFERENCE_SYNC !== "1")(
  "documents the S1 generic namespace replay race on the unmodified base module",
  async () => {
    const { default: ts } = await import("typescript");
    const source = execFileSync("git", ["show", "bc5974ef1b:web/src/lib/userPreferencesSync.ts"], {
      encoding: "utf8",
    });
    const { outputText } = ts.transpileModule(source, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    });
    const legacy = {} as {
      initializeUserPreferencesSync: typeof initializeUserPreferencesSync;
      queueUserPreferencePatch: typeof queueUserPreferencePatch;
      resetUserPreferencesSyncForTests: typeof resetUserPreferencesSyncForTests;
    };
    const modules: Record<string, unknown> = {
      "@/lib/randomUUID": uuidModule,
      "@/lib/terminalKeyBar": terminalBarModule,
      "@/lib/usagePreferencePatch": usagePatchModule,
      "@/lib/terminalKeyboardChanges": keyboardChangesModule,
    };
    new Function("exports", "require", outputText)(legacy, (path: string) => modules[path]);
    vi.useFakeTimers();
    const endpoint = { version: 1, settings: { host_colors: { first: "teal" } } };
    let complete!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            complete = resolve;
          }),
      )
      .mockImplementation(() => Promise.resolve(Response.json(endpoint)));
    try {
      await legacy.initializeUserPreferencesSync(endpoint, fetcher, "owner");
      legacy.queueUserPreferencePatch("host_colors", { second: "amber" });
      await vi.advanceTimersByTimeAsync(251);
      localStorage.removeItem(USER_PREFERENCES_DIRTY_KEY);
      localStorage.removeItem("omnigent:user-preferences-dirty-values");
      localStorage.setItem(
        "omnigent:host-colors",
        JSON.stringify({ first: "teal", second: "amber" }),
      );
      complete(Response.json(endpoint));
      await vi.advanceTimersByTimeAsync(251);
      expect(fetcher.mock.calls.map(([, request]) => JSON.parse(request.body))).toEqual([
        { value: { second: "amber" } },
        { value: { first: "teal", second: "amber" } },
      ]);
    } finally {
      legacy.resetUserPreferencesSyncForTests();
    }
  },
);

it("keeps the legacy import eligible after rejection and does not retry a permanent 413", async () => {
  vi.useFakeTimers();
  localStorage.setItem(
    LEGACY_BOARD_ROUTE_VIEW_KEY,
    JSON.stringify({ pins: { groups: [], tasks: ["task-1"] } }),
  );
  const rejected = vi.fn();
  window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected, { once: true });
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ detail: "Invalid preference update" }, { status: 422 }))
    .mockImplementation(() =>
      Promise.resolve(Response.json({ detail: "Too large" }, { status: 413 })),
    );
  const server = { version: 1, settings: { task_board: { replyTier: false } } };
  await initializeUserPreferencesSync(server, fetcher, "owner");
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(localStorage.getItem(TASK_BOARD_LEGACY_IMPORTED_KEY)).toBeNull();
  expect(rejected.mock.calls[0][0].detail.status).toBe(422);
  queueUserPreferencePatch("task_board", { replyTier: true });
  await vi.advanceTimersByTimeAsync(10000);
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("sends an offline board edit on reconnect and keeps it scoped to the previous account", async () => {
  vi.useFakeTimers();
  const server = { version: 1, settings: { task_board: { theme: "dark" } } };
  const fetcher = vi.fn().mockImplementation(() =>
    Promise.resolve(
      Response.json({
        version: 1,
        settings: { task_board: { theme: "dark", replyTier: true } },
      }),
    ),
  );
  await initializeUserPreferencesSync(undefined, fetcher, "owner");
  deactivateUserPreferencesSync();
  queueUserPreferencePatch("task_board", { replyTier: true });
  await initializeUserPreferencesSync(server, fetcher, "other");
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).not.toHaveBeenCalled();
  await initializeUserPreferencesSync(server, fetcher, "owner");
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({ value: { replyTier: true } });
});

it("retains an explicit first-boot edit until identity and preferences arrive", async () => {
  vi.useFakeTimers();
  queueUserPreferencePatch("task_board", { doneMin: 5 });
  const server = { version: 1, settings: { task_board: { doneMin: 3, replyTier: true } } };
  const fetcher = vi.fn().mockResolvedValue(
    Response.json({
      version: 1,
      settings: { task_board: { doneMin: 5, replyTier: true } },
    }),
  );
  await initializeUserPreferencesSync(server, fetcher, "owner");
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({ value: { doneMin: 5 } });
  expect(JSON.parse(localStorage.getItem(TASK_BOARD_STORAGE_KEY)!)).toEqual({
    doneMin: 5,
    replyTier: true,
  });
});

it("keeps newer per-host alias edits while an older alias patch is acknowledged", async () => {
  vi.useFakeTimers();
  let finish!: (response: Response) => void;
  const fetcher = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    )
    .mockResolvedValueOnce(
      Response.json({
        version: 1,
        settings: { task_board: { hostAliases: { second: "remote", third: "bench" } } },
      }),
    );
  await initializeUserPreferencesSync(
    { version: 1, settings: { task_board: { hostAliases: { first: "desk" } } } },
    fetcher,
    "owner",
  );
  queueUserPreferencePatch("task_board", { hostAliases: { first: null } });
  await vi.advanceTimersByTimeAsync(251);
  queueUserPreferencePatch("task_board", { hostAliases: { third: "bench" } });
  finish(
    Response.json({ version: 1, settings: { task_board: { hostAliases: { second: "remote" } } } }),
  );
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher.mock.calls.map(([, request]) => JSON.parse(request.body))).toEqual([
    { value: {}, task_board_host_aliases: { first: null } },
    { value: {}, task_board_host_aliases: { third: "bench" } },
  ]);
  expect(JSON.parse(localStorage.getItem(TASK_BOARD_STORAGE_KEY)!)).toEqual({
    hostAliases: { second: "remote", third: "bench" },
  });
});

it("rebases a pool edit onto the latest arrangement and writes only the changed window", async () => {
  vi.useFakeTimers();
  const group = { id: "first", name: "First", accounts: ["codex"], open: true };
  const concurrentGroup = { id: "second", name: "Second", accounts: ["claude"], open: true };
  const currentBands = [group, concurrentGroup];
  const movedBands = [
    { ...concurrentGroup, accounts: ["claude", "codex"] },
    { ...group, accounts: [] },
  ];
  const envelope = (bands: typeof currentBands, windows: Record<string, string> = {}) => ({
    version: 1 as const,
    settings: {
      usage_context: {
        ...DEFAULT_USAGE_CONTEXT_PREFERENCES,
        board: { ...DEFAULT_USAGE_CONTEXT_PREFERENCES.board, bands, windows },
      },
    },
  });
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ detail: { bands: currentBands } }, { status: 409 }))
    .mockResolvedValueOnce(Response.json(envelope(movedBands, { claude: "remote-window" })))
    .mockResolvedValueOnce(
      Response.json(envelope(movedBands, { claude: "remote-window", codex: "local-window" })),
    );
  await initializeUserPreferencesSync(envelope([group]), fetcher, "alice");
  await expect(
    editUsageBoardArrangement(({ bands }) => {
      const destination = bands[1];
      return destination
        ? [
            { ...destination, accounts: [...destination.accounts, "codex"] },
            { ...bands[0], accounts: [] },
          ]
        : bands;
    }),
  ).resolves.toEqual(movedBands);
  const preferences = readUsageContextPreferences();
  writeUsageContextPreferences({
    ...preferences,
    board: {
      ...preferences.board,
      windows: { ...preferences.board.windows, codex: "local-window" },
    },
  });
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher.mock.calls.map(([, request]) => JSON.parse(request.body))).toEqual([
    { value: {}, usage_board_bands: { expected: [group], next: [group] } },
    { value: {}, usage_board_bands: { expected: currentBands, next: movedBands } },
    { value: { board: { windows: { codex: "local-window" } } } },
  ]);
  expect(readUsageContextPreferences().board).toMatchObject({
    bands: movedBands,
    windows: { claude: "remote-window", codex: "local-window" },
  });
});

it("sends visibility intent for the edited pools only", async () => {
  vi.useFakeTimers();
  const fetcher = vi.fn().mockResolvedValue(Response.json({ version: 1, settings: {} }));
  const preferences = DEFAULT_USAGE_CONTEXT_PREFERENCES;
  await initializeUserPreferencesSync(
    { version: 1, settings: { usage_context: preferences } },
    fetcher,
    "alice",
  );
  const change = (hidden: string[]) =>
    writeUsageContextPreferences({ ...preferences, board: { ...preferences.board, hidden } });
  change(["codex"]);
  change(["codex", "claude"]);
  change(["claude"]);
  await vi.advanceTimersByTimeAsync(251);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({
    value: { board: { hidden: { codex: true, claude: false } } },
  });
});

it("surfaces a conflicting settings snapshot before replacing local settings", async () => {
  const first = { id: "first", name: "First", accounts: ["codex"], open: true };
  const deleted = { id: "deleted", name: "Deleted", accounts: [], open: true };
  const preferences = DEFAULT_USAGE_CONTEXT_PREFERENCES;
  const usage = { ...preferences, board: { ...preferences.board, bands: [first] } };
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ detail: { bands: [] } }, { status: 409 }));
  await initializeUserPreferencesSync(
    { version: 1, settings: { usage_context: usage } },
    fetcher,
    "alice",
  );
  localStorage.setItem("omnigent:ui-font-size", "16");
  const imported = applyImportedSettings({
    version: 1,
    settings: {
      "omnigent:ui-font-size": "18",
      "omnigent:usage-context-preferences": JSON.stringify({
        ...usage,
        board: { ...usage.board, bands: [first, deleted] },
      }),
    },
  });
  await expect(Promise.resolve(imported)).rejects.toThrow(/groups changed/i);
  expect(fetcher).toHaveBeenCalledOnce();
  expect(localStorage.getItem("omnigent:ui-font-size")).toBe("16");
});

describe("terminal bar preference synchronization", () => {
  function mobileValue() {
    const terminalBar = defaultTerminalBar();
    const terminalButtons = projectLegacy(terminalBar);
    return {
      version: 2 as const,
      enabled: true,
      buttons: [],
      chatActionsRevision: 1 as const,
      terminalBar,
      terminalBarPreset: structuredClone(terminalBar),
      terminalButtons,
      terminalSecondRow: true,
      terminalLegacyBasis: legacyFingerprint(terminalButtons, true),
    };
  }

  it("leaves an unacknowledged scoped edit out of the rollback client's queue", async () => {
    vi.useFakeTimers();
    const mobile = {
      ...mobileValue(),
      terminalKeyboard: { v: 1, pasteBoxMode: { windows: "always" } },
    };
    const envelope = { version: 1, settings: { mobile_assistant: mobile } };
    const offline = vi.fn().mockRejectedValue(new Error("offline"));
    await initializeUserPreferencesSync(envelope, offline, "alice");
    const change = { platform: "macos", field: "pasteBoxMode", value: "never" } as const;
    expect(writeTerminalKeyboardChange(change)).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);
    expect(offline).toHaveBeenCalledOnce();
    resetUserPreferencesSyncForTests();

    // Full-history rollback checks exercise the previously installed module.
    // Shallow checkouts still verify the queue format and new-client replay.
    if (process.env.OMNIGENT_TEST_LEGACY_PREFERENCE_SYNC === "1") {
      const { default: ts } = await import("typescript");
      const source = execFileSync(
        "git",
        ["show", `${LEGACY_PREFERENCE_SYNC_SHA}:web/src/lib/userPreferencesSync.ts`],
        { encoding: "utf8" },
      );
      const { outputText } = ts.transpileModule(source, {
        compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
      });
      const legacy = {} as {
        initializeUserPreferencesSync: typeof initializeUserPreferencesSync;
        resetUserPreferencesSyncForTests: typeof resetUserPreferencesSyncForTests;
      };
      new Function("exports", "require", outputText)(legacy, (path: string) => {
        expect(path).toBe("@/lib/terminalKeyBar");
        return { canonicalTerminalFields };
      });
      const rollback = vi.fn().mockResolvedValue(Response.json(envelope));
      try {
        await legacy.initializeUserPreferencesSync(envelope, rollback, "alice");
        await vi.advanceTimersByTimeAsync(251);
        expect(rollback).not.toHaveBeenCalled();
        expect(readMobileAssistantPreferences().terminalBar).toEqual(mobile.terminalBar);
        expect(readTerminalKeyboardPreferences()).toEqual(mobile.terminalKeyboard);
      } finally {
        legacy.resetUserPreferencesSyncForTests();
      }
    }

    expect(localStorage.getItem(USER_PREFERENCES_DIRTY_KEY)).toBeNull();
    expect(localStorage.getItem("omnigent:user-preferences-dirty-values")).toBeNull();
    const updated = {
      ...mobile,
      terminalKeyboard: { v: 1, pasteBoxMode: { windows: "always", macos: "never" } },
    };
    const reinstalled = vi
      .fn()
      .mockResolvedValue(Response.json({ version: 1, settings: { mobile_assistant: updated } }));
    await initializeUserPreferencesSync(envelope, reinstalled, "alice");
    await vi.advanceTimersByTimeAsync(251);
    expect(JSON.parse(reinstalled.mock.calls[0][1].body).terminal_keyboard.changes).toEqual([
      change,
    ]);
    expect(readTerminalKeyboardPreferences()).toEqual(updated.terminalKeyboard);
  });

  it("replays a scoped write after the server rolls back and then accepts the format again", async () => {
    vi.useFakeTimers();
    const mobile = mobileValue();
    const envelope = { version: 1, settings: { mobile_assistant: mobile } };
    const change = { platform: "linux", field: "pasteBoxMode", value: "always" } as const;
    const keyboard = { v: 1, pasteBoxMode: { linux: "always" } };
    const fetcher = vi.fn().mockImplementationOnce((_, init: RequestInit) => {
      if (process.env.OMNIGENT_TEST_LEGACY_PREFERENCE_SYNC === "1") {
        const schemas = execFileSync(
          "git",
          ["show", `${LEGACY_PREFERENCE_SYNC_SHA}:omnigent/server/schemas.py`],
          { encoding: "utf8" },
        );
        const source = schemas.slice(
          schemas.indexOf("class UserPreferenceNamespacePatchRequest"),
          schemas.indexOf("class CurrentUserResponse"),
        );
        const python =
          process.platform === "win32" ? "../.venv/Scripts/python.exe" : "../.venv/bin/python";
        // The old endpoint maps extra_forbidden from this model to the 422 below.
        execFileSync(
          python,
          [
            "-c",
            `
import json
import sys
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError

source, request = json.load(sys.stdin)
exec(source)
try:
    UserPreferenceNamespacePatchRequest.model_validate_json(request)
except ValidationError as exc:
    error, = exc.errors()
    assert error["loc"] == ("terminal_keyboard",)
    assert error["type"] == "extra_forbidden"
else:
    raise AssertionError("Legacy model accepted a scoped patch")
`,
          ],
          { input: JSON.stringify([source, init.body]) },
        );
      }
      return Promise.resolve(
        Response.json({ detail: "Invalid preferences payload" }, { status: 422 }),
      );
    });
    await initializeUserPreferencesSync(envelope, fetcher, "alice");
    expect(writeTerminalKeyboardChange(change)).toBe("saved");
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetcher).toHaveBeenCalledOnce();
    expect(isUserPreferenceNamespaceDirty("mobile_assistant")).toBe(true);
    expect(readTerminalKeyboardPreferences()).toEqual(keyboard);

    fetcher
      .mockResolvedValueOnce(Response.json({ user_id: "alice", preferences: envelope }))
      .mockResolvedValueOnce(
        Response.json({
          version: 1,
          settings: { mobile_assistant: { ...mobile, terminalKeyboard: keyboard } },
        }),
      );
    await refreshUserPreferencesFromServer();
    await vi.advanceTimersByTimeAsync(251);
    expect(JSON.parse(fetcher.mock.calls[2][1].body)).toEqual(
      JSON.parse(fetcher.mock.calls[0][1].body),
    );
    expect(isUserPreferenceNamespaceDirty("mobile_assistant")).toBe(false);
    expect(readTerminalKeyboardPreferences()).toEqual(keyboard);
  });

  it.each(["before", "after"])(
    "preserves a refreshed replay whose timer fires %s the late old-server rejection",
    async (order) => {
      vi.useFakeTimers();
      const mobile = mobileValue();
      const envelope = { version: 1, settings: { mobile_assistant: mobile } };
      const change = { platform: "linux", field: "pasteBoxMode", value: "always" } as const;
      const keyboard = { v: 1, pasteBoxMode: { linux: "always" } };
      let finishOldPatch!: (response: Response) => void;
      const fetcher = vi
        .fn()
        .mockImplementationOnce(
          () =>
            new Promise<Response>((resolve) => {
              finishOldPatch = resolve;
            }),
        )
        .mockResolvedValueOnce(Response.json({ user_id: "alice", preferences: envelope }))
        .mockResolvedValueOnce(
          Response.json({
            ...envelope,
            settings: { mobile_assistant: { ...mobile, terminalKeyboard: keyboard } },
          }),
        );
      await initializeUserPreferencesSync(envelope, fetcher, "alice");
      expect(writeTerminalKeyboardChange(change)).toBe("saved");
      await vi.advanceTimersByTimeAsync(251);
      await refreshUserPreferencesFromServer();
      if (order === "before") await vi.advanceTimersByTimeAsync(251);
      expect(fetcher).toHaveBeenCalledTimes(2);

      finishOldPatch(Response.json({ detail: "Invalid preferences payload" }, { status: 422 }));
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(251);
      const patchPath = "/v1/me/preferences/mobile_assistant";
      expect(fetcher.mock.calls.map(([path]) => path)).toEqual([patchPath, "/v1/me", patchPath]);
      expect(JSON.parse(fetcher.mock.calls[2][1].body).terminal_keyboard.changes).toEqual([change]);
      expect(isUserPreferenceNamespaceDirty("mobile_assistant")).toBe(false);
      expect(readTerminalKeyboardPreferences()).toEqual(keyboard);
    },
  );

  it.each([null, "F9", "F8"])(
    "drops only the rejected binding and retries the rest (newer binding: %s)",
    async (newerCode) => {
      vi.useFakeTimers();
      const mobile = mobileValue();
      const envelope = { version: 1, settings: { mobile_assistant: mobile } };
      const paste = { platform: "linux", field: "pasteBoxMode", value: "always" } as const;
      const conflicting: TerminalKeyboardChange = {
        platform: "macos",
        field: "lineStart",
        value: [{ code: "F8", modifiers: [] }],
      };
      const replacement: TerminalKeyboardChange = {
        platform: "macos",
        field: "lineStart",
        value: [{ code: newerCode ?? "F9", modifiers: [] }],
      };
      const accepted = newerCode ? [paste, replacement] : [paste];
      let reject!: (response: Response) => void;
      const fetcher = vi
        .fn()
        .mockImplementationOnce(
          () =>
            new Promise<Response>((resolve) => {
              reject = resolve;
            }),
        )
        .mockResolvedValueOnce(new Response(null, { status: 200 }));
      await initializeUserPreferencesSync(envelope, fetcher, "alice");
      expect(writeTerminalKeyboardChange(paste)).toBe("saved");
      expect(writeTerminalKeyboardChange(conflicting)).toBe("saved");
      await vi.advanceTimersByTimeAsync(251);
      const payload = JSON.parse(fetcher.mock.calls[0][1].body);
      expect(payload.terminal_keyboard.changes).toEqual([paste, conflicting]);
      if (newerCode) expect(writeTerminalKeyboardChange(replacement)).toBe("saved");

      const message = "That shortcut is already used by Delete to start of line.";
      const listener = vi.fn();
      window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, listener, { once: true });
      reject(
        Response.json(
          { detail: { code: "terminal_keyboard_conflict", change_index: 1, message } },
          { status: 422 },
        ),
      );
      await vi.advanceTimersByTimeAsync(251);
      expect(fetcher).toHaveBeenCalledTimes(2);
      expect(JSON.parse(fetcher.mock.calls[1][1].body).terminal_keyboard.changes).toEqual(accepted);
      expect(listener.mock.calls[0][0].detail.detail).toBe(message);
      expect(isUserPreferenceNamespaceDirty("mobile_assistant")).toBe(false);
      const local = readTerminalKeyboardPreferences();
      expect(local.pasteBoxMode).toEqual({ linux: "always" });
      expect(local.bindings?.lineStart?.platformOverrides?.macos).toEqual(
        newerCode ? replacement.value : undefined,
      );
    },
  );

  it("sends and retries only the edited terminal keyboard fields", async () => {
    vi.useFakeTimers();
    const originalKeyboard = {
      v: 1,
      pasteBoxMode: { windows: "whenBlocked" },
      bindings: {
        newline: { platformOverrides: { macos: [{ code: "F8", modifiers: [] }] } },
      },
    };
    const mobile = { ...mobileValue(), terminalKeyboard: originalKeyboard };
    const envelope = { version: 1, settings: { mobile_assistant: mobile } };
    let acknowledge!: (response: Response) => void;
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    fetcher.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          acknowledge = resolve;
        }),
    );
    await initializeUserPreferencesSync(envelope, fetcher, "alice");

    const pasteEdit = { platform: "macos", field: "pasteBoxMode", value: "never" } as const;
    const bindingReset = { platform: "macos", field: "newline", value: null } as const;
    const mapEdit = {
      platform: "linux",
      field: "modifierMap",
      value: { ctrl: "ctrl", alt: "cmd", meta: "alt" },
    } as const;
    expect(writeTerminalKeyboardChange(pasteEdit)).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);
    const first = JSON.parse(fetcher.mock.calls[0][1].body);
    expect(first.value).toEqual({});
    expect(first.terminal_keyboard.changes).toEqual([pasteEdit]);

    expect(writeTerminalKeyboardChange(bindingReset)).toBe("saved");
    expect(writeTerminalKeyboardChange(mapEdit)).toBe("saved");
    // A canonical response can include a newer choice from the other device.
    acknowledge(
      Response.json({
        ...envelope,
        settings: {
          mobile_assistant: {
            ...mobile,
            terminalKeyboard: {
              ...originalKeyboard,
              pasteBoxMode: { windows: "always", macos: "never" },
            },
          },
        },
      }),
    );
    await vi.advanceTimersByTimeAsync(300);
    const second = JSON.parse(fetcher.mock.calls[1][1].body);
    expect(second.value).toEqual({});
    expect(second.terminal_keyboard.changes).toEqual([bindingReset, mapEdit]);
    expect(readTerminalKeyboardPreferences().pasteBoxMode).toEqual({
      windows: "always",
      macos: "never",
    });
    expect(
      readTerminalKeyboardPreferences().bindings?.newline?.platformOverrides?.macos,
    ).toBeUndefined();

    const keys = resolveTerminalKeys({ ...readMobileAssistantPreferences() }).keys;
    expect(writeTerminalKeyPreferences({ terminalKeys: keys })).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);
    const unrelated = JSON.parse(fetcher.mock.calls[2][1].body);
    expect(unrelated.value).toHaveProperty("terminalKeys");
    expect(unrelated.value).not.toHaveProperty("terminalKeyboard");
    expect(unrelated).not.toHaveProperty("terminal_keyboard");
  });

  it.each(["legacy", "scoped"])(
    "retains a %s offline keyboard edit across reload and a toolbar save",
    async (kind) => {
      vi.useFakeTimers();
      const envelope = { version: 1, settings: { mobile_assistant: mobileValue() } };
      const offline = vi.fn().mockRejectedValue(new Error("offline"));
      await initializeUserPreferencesSync(envelope, offline, "alice");
      const keyboard = { v: 1, pasteBoxMode: { macos: "never" } } as const;
      const change = { platform: "macos", field: "pasteBoxMode", value: "never" } as const;
      const saved =
        kind === "legacy"
          ? writeTerminalKeyboardPreferences(keyboard)
          : writeTerminalKeyboardChange(change);
      expect(saved).toBe("saved");
      await vi.advanceTimersByTimeAsync(251);
      expect(offline).toHaveBeenCalledOnce();

      resetUserPreferencesSyncForTests();
      const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
      await initializeUserPreferencesSync(envelope, fetcher, "alice");
      expect(readTerminalKeyboardPreferences().pasteBoxMode).toEqual(keyboard.pasteBoxMode);
      const { keys } = resolveTerminalKeys({ ...readMobileAssistantPreferences() });
      expect(
        writeTerminalKeyPreferences({
          terminalKeys: { ...keys, shell: { ...keys.shell, enabled: false } },
        }),
      ).toBe("saved");
      await vi.advanceTimersByTimeAsync(251);
      const [request] = fetcher.mock.calls;
      const payload = JSON.parse(request[1].body);
      expect(payload.value.terminalKeysEnabled).toBe(false);
      if (kind === "legacy") expect(payload.value.terminalKeyboard).toEqual(keyboard);
      else {
        expect(payload.value).not.toHaveProperty("terminalKeyboard");
        expect(payload.terminal_keyboard.changes).toEqual([change]);
      }
    },
  );

  it.each([
    ["refresh", "scoped"],
    ["patch", "scoped"],
    ["patch", "legacy"],
  ])("keeps the latest keyboard when %s responds first to a %s save", async (first, kind) => {
    vi.useFakeTimers();
    const withKeyboard = (windows: "always" | "never", macos?: "never") => ({
      version: 1,
      settings: {
        mobile_assistant: {
          ...mobileValue(),
          terminalKeyboard: { v: 1, pasteBoxMode: { windows, macos } },
        },
      },
    });
    const me = (preferences: ReturnType<typeof withKeyboard>) =>
      Response.json({ user_id: "alice", preferences });
    let finishPatch!: (response: Response) => void;
    let finishRefresh!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            finishPatch = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            finishRefresh = resolve;
          }),
      )
      .mockImplementationOnce(() => Promise.resolve(me(withKeyboard("never", "never"))));
    await initializeUserPreferencesSync(withKeyboard("always"), fetcher, "alice");
    const result =
      kind === "legacy"
        ? writeTerminalKeyboardPreferences({
            v: 1,
            pasteBoxMode: { windows: "never", macos: "never" },
          })
        : writeTerminalKeyboardChange({
            platform: "macos",
            field: "pasteBoxMode",
            value: "never",
          });
    expect(result).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);
    const refresh = refreshUserPreferencesFromServer();
    if (first === "refresh") {
      finishRefresh(me(withKeyboard("never", "never")));
      await refresh;
      finishPatch(Response.json(withKeyboard("always", "never")));
    } else {
      finishPatch(Response.json(withKeyboard("never", "never")));
      await vi.advanceTimersByTimeAsync(0);
      finishRefresh(me(withKeyboard("always")));
      await refresh;
    }
    await vi.advanceTimersByTimeAsync(300);
    expect(readTerminalKeyboardPreferences().pasteBoxMode).toEqual({
      windows: "never",
      macos: "never",
    });
    expect(fetcher.mock.calls.map((call) => call[0])).toEqual([
      "/v1/me/preferences/mobile_assistant",
      "/v1/me",
      "/v1/me",
    ]);
  });

  it("does not replay a committed legacy keyboard snapshot with a newer toolbar edit", async () => {
    vi.useFakeTimers();
    const mobile = mobileValue();
    const envelope = { version: 1, settings: { mobile_assistant: mobile } };
    let acknowledge!: (response: Response) => void;
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    fetcher.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          acknowledge = resolve;
        }),
    );
    await initializeUserPreferencesSync(envelope, fetcher, "alice");
    const keyboard = { v: 1, pasteBoxMode: { macos: "always" } } as const;
    expect(writeTerminalKeyboardPreferences(keyboard)).toBe("saved");
    const change = { platform: "macos", field: "pasteBoxMode", value: "never" } as const;
    expect(writeTerminalKeyboardChange(change)).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);
    const combined = JSON.parse(fetcher.mock.calls[0][1].body);
    expect(combined.value.terminalKeyboard).toEqual(keyboard);
    expect(combined.terminal_keyboard.changes).toEqual([change]);

    const { keys } = resolveTerminalKeys({ ...readMobileAssistantPreferences() });
    expect(
      writeTerminalKeyPreferences({
        terminalKeys: { ...keys, shell: { ...keys.shell, enabled: false } },
      }),
    ).toBe("saved");
    const savedKeyboard = { v: 1, pasteBoxMode: { macos: "never" } };
    acknowledge(
      Response.json({
        ...envelope,
        settings: { mobile_assistant: { ...combined.value, terminalKeyboard: savedKeyboard } },
      }),
    );
    await vi.advanceTimersByTimeAsync(251);
    const toolbar = JSON.parse(fetcher.mock.calls[1][1].body);
    expect(toolbar.value.terminalKeysEnabled).toBe(false);
    expect(toolbar.value).not.toHaveProperty("terminalKeyboard");
    expect(toolbar).not.toHaveProperty("terminal_keyboard");
    expect(readTerminalKeyboardPreferences()).toEqual(savedKeyboard);
  });

  it("preserves terminal maps and bindings when an older editor deletes the app shortcut namespace", async () => {
    vi.useFakeTimers();
    const terminalKeyboard: TerminalKeyboardPreferences = {
      v: 1,
      pasteBoxMode: { macos: "never", windows: "always" },
      modifierMap: { macos: { ctrl: "ctrl", alt: "cmd", meta: "alt" } },
      bindings: {
        lineStart: {
          platformOverrides: { windows: [{ code: "KeyA", modifiers: ["control", "shift"] }] },
        },
      },
    };
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          mobile_assistant: mobileValue(),
          keyboard_shortcuts: {
            version: 1,
            actions: { newSession: { common: [{ code: "F9", modifiers: [] }] } },
          },
        },
      },
      fetcher,
      "alice",
    );
    expect(writeTerminalKeyboardPreferences(terminalKeyboard)).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);
    const mobile = JSON.parse(fetcher.mock.calls[0][1].body).value;
    expect(mobile.terminalKeyboard).toEqual(terminalKeyboard);
    resetShortcutPreference("newSession");
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher.mock.calls[1][0]).toBe("/v1/me/preferences/keyboard_shortcuts");
    expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({ value: null });
    fetcher.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          user_id: "alice",
          preferences: { version: 1, settings: { mobile_assistant: mobile } },
        }),
      ),
    );
    await refreshUserPreferencesFromServer();
    expect(readKeyboardShortcutPreferences().actions).toEqual({});
    expect(readTerminalKeyboardPreferences()).toEqual(terminalKeyboard);
  });

  it("round-trips both surfaces and the unmodified circle envelope through a legacy client's edit", async () => {
    vi.useFakeTimers();
    const { chatActionsRevision: _unused, ...legacy } = mobileValue();
    const value = {
      ...legacy,
      buttons: [{ label: "Old", binding: { kind: "text", text: "^C" }, id: "old" }],
    };
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: value } },
      fetcher,
      "alice",
    );
    const { keys } = resolveTerminalKeys({ ...readMobileAssistantPreferences() });
    expect(
      writeTerminalKeyPreferences({
        terminalKeys: { ...keys, shell: { ...keys.shell, enabled: false } },
        terminalKeysPreset: { native: keys.native },
        terminalKeyboard: { v: 1 },
      }),
    ).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher).toHaveBeenCalledOnce();
    const sent = JSON.parse(fetcher.mock.calls[0][1].body).value;
    expect(sent).not.toHaveProperty("chatActionsRevision");
    expect(JSON.stringify(sent.buttons)).toBe(JSON.stringify(value.buttons));
    expect(sent.terminalKeysEnabled).toBe(false);

    const updatedCircle = [{ label: "Old client edit", id: "new-button" }];
    fetcher.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          user_id: "alice",
          preferences: {
            version: 1,
            settings: {
              mobile_assistant: { ...sent, buttons: updatedCircle, terminalKeysEnabled: true },
            },
          },
        }),
      ),
    );
    await refreshUserPreferencesFromServer();
    const reconciled = resolveTerminalKeys({ ...readMobileAssistantPreferences() });
    expect(reconciled.keys.shell.enabled).toBe(true);
    expect(reconciled.keys.native).toEqual(keys.native);
    expect(reconciled.preset.native).toEqual(keys.native);
    expect(writeTerminalKeyPreferences({ terminalKeyboard: { v: 1, bindings: {} } })).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);
    const next = JSON.parse(fetcher.mock.calls[2][1].body).value;
    expect(JSON.stringify(next.buttons)).toBe(JSON.stringify(updatedCircle));
    expect(next).not.toHaveProperty("chatActionsRevision");
  });

  it("hydrates the layout and preset without a write-back, then syncs a width-only edit", async () => {
    vi.useFakeTimers();
    const value = mobileValue();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: value } },
      fetcher,
      "alice",
    );
    await vi.advanceTimersByTimeAsync(2000);
    expect(fetcher).not.toHaveBeenCalled();
    const preferences = readMobileAssistantPreferences();
    expect(preferences.terminalBar).toEqual(value.terminalBar);
    expect(preferences.terminalBarPreset).toEqual(value.terminalBarPreset);
    preferences.terminalBar!.top.keys[0].width = 1;
    writeMobileAssistantPreferences(preferences);
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher).toHaveBeenCalledOnce();
    const sent = JSON.parse(fetcher.mock.calls[0][1].body).value;
    expect(sent.terminalBar.top.keys[0].width).toBe(1);
    expect(sent.terminalBarPreset).toEqual(value.terminalBarPreset);
  });

  it("retains an offline layout and sends its newer edit after a stale ACK", async () => {
    vi.useFakeTimers();
    const value = mobileValue();
    let acknowledge!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          acknowledge = resolve;
        }),
      )
      .mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: value } },
      vi.fn().mockRejectedValue(new TypeError("offline")),
      "alice",
    );
    const offline = readMobileAssistantPreferences();
    offline.terminalBar!.top.keys[0].width = 1;
    writeMobileAssistantPreferences(offline);
    expect(readMobileAssistantPreferences().terminalBar!.top.keys[0].width).toBe(1);
    await vi.advanceTimersByTimeAsync(251);
    deactivateUserPreferencesSync();
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: value } },
      fetcher,
      "alice",
    );
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher).toHaveBeenCalledOnce();
    const edited = readMobileAssistantPreferences();
    edited.terminalBar!.top.keys[1].width = 1;
    writeMobileAssistantPreferences(edited);
    await vi.advanceTimersByTimeAsync(251);
    acknowledge(new Response(null, { status: 200 }));
    await vi.advanceTimersByTimeAsync(1);
    expect(fetcher).toHaveBeenCalledTimes(2);
    const sent = JSON.parse(fetcher.mock.calls[1][1].body).value;
    expect(
      sent.terminalBar.top.keys.slice(0, 2).map((key: { width: number }) => key.width),
    ).toEqual([1, 1]);
    expect(readMobileAssistantPreferences().terminalBar).toEqual(sent.terminalBar);
  });

  it("sends a preset-only edit and restores the server layout with visible rejection detail", async () => {
    vi.useFakeTimers();
    const value = mobileValue();
    const fetcher = vi
      .fn()
      .mockResolvedValue(
        Response.json({ detail: "preferences exceed the 64 KiB limit" }, { status: 422 }),
      );
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: value } },
      fetcher,
      "alice",
    );
    const rejected = vi.fn();
    window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected);
    const preferences = readMobileAssistantPreferences();
    preferences.terminalBarPreset!.top.keys[0].width = 1;
    writeMobileAssistantPreferences(preferences);
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher).toHaveBeenCalledOnce();
    expect(
      JSON.parse(fetcher.mock.calls[0][1].body).value.terminalBarPreset.top.keys[0].width,
    ).toBe(1);
    expect(readMobileAssistantPreferences().terminalBarPreset).toEqual(value.terminalBarPreset);
    expect(rejected.mock.calls[0][0].detail).toMatchObject({
      namespace: "mobile_assistant",
      detail: "preferences exceed the 64 KiB limit",
    });
    window.removeEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected);
  });
});

describe("acknowledged preference saves", () => {
  it.each([
    { transition: "account", owner: "bob", server: "server-a" },
    { transition: "server", owner: "alice", server: "server-b" },
  ])("ignores a delayed 422 body after a $transition switch", async ({ owner, server }) => {
    vi.useFakeTimers();
    let releaseBody!: (body: { detail: string }) => void;
    const delayedBody = new Promise<{ detail: string }>((resolve) => {
      releaseBody = resolve;
    });
    const oldResponse = new Response(null, { status: 422 });
    const readBody = vi.spyOn(oldResponse, "json").mockReturnValue(delayedBody);
    const oldFetcher = vi.fn().mockResolvedValue(oldResponse);
    await initializeUserPreferencesSync(
      { version: 1, settings: {} },
      oldFetcher,
      "alice",
      "server-a",
    );
    queueUserPreferencePatch("keep_warm", { cells: {} });
    await vi.advanceTimersByTimeAsync(251);
    expect(readBody).toHaveBeenCalledOnce();

    let acknowledge!: (response: Response) => void;
    const currentFetcher = vi.fn().mockReturnValue(
      new Promise<Response>((resolve) => {
        acknowledge = resolve;
      }),
    );
    await initializeUserPreferencesSync(
      { version: 1, settings: { keep_warm: { cells: { h2: { codex: { main: true } } } } } },
      currentFetcher,
      owner,
      server,
    );
    localStorage.setItem(KEEP_WARM_STORAGE_KEY, JSON.stringify({ cells: {} }));
    const currentSave = queueAcknowledgedUserPreferencePatch("keep_warm", { cells: {} });
    const settled: string[] = [];
    void currentSave.then(
      () => settled.push("saved"),
      (error: Error) => settled.push(error.message),
    );
    await vi.advanceTimersByTimeAsync(251);
    expect(currentFetcher).toHaveBeenCalledOnce();

    releaseBody({ detail: "Alice's settings were rejected" });
    await vi.advanceTimersByTimeAsync(0);
    expect(settled).toEqual([]);
    expect(JSON.parse(localStorage.getItem(KEEP_WARM_STORAGE_KEY)!)).toEqual({ cells: {} });
    const dirty = JSON.parse(localStorage.getItem("omnigent:user-preferences-dirty-values")!);
    expect(dirty[`${server}:${owner}`]).toEqual({ keep_warm: { cells: {} } });

    acknowledge(new Response(null, { status: 200 }));
    await currentSave;
    expect(settled).toEqual(["saved"]);
  });

  it("waits for the exact value when an older patch is in flight", async () => {
    vi.useFakeTimers();
    let resolveOld!: (response: Response) => void;
    let resolveNew!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveOld = resolve;
        }),
      )
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveNew = resolve;
        }),
      );
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    queueUserPreferencePatch("keep_warm", { cells: {} });
    await vi.advanceTimersByTimeAsync(251);
    const settled = vi.fn();
    const next = queueAcknowledgedUserPreferencePatch("keep_warm", {
      cells: { h1: { codex: { main: true } } },
    });
    void next.then(settled);
    await vi.advanceTimersByTimeAsync(251);
    resolveOld(new Response(null, { status: 200 }));
    await vi.advanceTimersByTimeAsync(1);
    expect(settled).not.toHaveBeenCalled();
    resolveNew(new Response(null, { status: 200 }));
    await next;
    expect(settled).toHaveBeenCalledOnce();
  });

  it("returns the 422 detail and does not retry a rejected save", async () => {
    vi.useFakeTimers();
    const fetcher = vi
      .fn()
      .mockImplementation(() =>
        Promise.resolve(Response.json({ detail: "64 KiB: 20 hosts, 30 columns" }, { status: 422 })),
      );
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    const save = queueAcknowledgedUserPreferencePatch("keep_warm", { cells: {} });
    const rejected = expect(save).rejects.toThrow("64 KiB: 20 hosts, 30 columns");
    await vi.advanceTimersByTimeAsync(251);
    await rejected;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetcher).toHaveBeenCalledOnce();
  });

  it("rejects superseded, aborted, unavailable and disposed observers", async () => {
    vi.useFakeTimers();
    await expect(queueAcknowledgedUserPreferencePatch("keep_warm", {})).rejects.toThrow(
      "not ready",
    );
    await initializeUserPreferencesSync({ version: 1, settings: {} }, vi.fn(), "alice");
    const previous = queueAcknowledgedUserPreferencePatch("keep_warm", { cells: {} });
    const replaced = expect(previous).rejects.toThrow("newer edit");
    queueUserPreferencePatch("keep_warm", { cells: { h1: {} } });
    await replaced;
    const controller = new AbortController();
    const aborted = queueAcknowledgedUserPreferencePatch(
      "keep_warm",
      { cells: {} },
      controller.signal,
    );
    const cancelled = expect(aborted).rejects.toThrow("cancelled");
    controller.abort();
    await cancelled;
    const pending = queueAcknowledgedUserPreferencePatch("keep_warm", { cells: {} });
    const disposed = expect(pending).rejects.toThrow("account or server changed");
    deactivateUserPreferencesSync();
    await disposed;
  });

  it("settles permanent transport failures and a hung request instead of hanging", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockRejectedValue(new Error("offline"));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    const failed = queueAcknowledgedUserPreferencePatch("keep_warm", { cells: {} });
    const failure = expect(failed).rejects.toThrow("Couldn't save");
    await vi.advanceTimersByTimeAsync(10_000);
    await failure;
    fetcher.mockReturnValue(new Promise(() => {}));
    const hung = queueAcknowledgedUserPreferencePatch("keep_warm", { cells: { h1: {} } });
    const timedOut = expect(hung).rejects.toThrow("wasn't confirmed");
    await vi.advanceTimersByTimeAsync(30_001);
    await timedOut;
  });
});

describe("user preference synchronization", () => {
  it("syncs idle reminders independently and clears them on an owner switch", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { child_idle: { enabled: true } } },
      fetcher,
      "alice",
    );
    expect(JSON.parse(localStorage.getItem("omnigent:child-idle") ?? "null")).toEqual({
      enabled: true,
    });
    expect(localStorage.getItem("omnigent:keep-warm")).toBeNull();
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "bob");
    expect(localStorage.getItem("omnigent:child-idle")).toBeNull();
  });
  it("retains a legacy worktree opt-in on an older server until migration", async () => {
    localStorage.setItem("omnigent:always-use-worktree", "true");
    await initializeUserPreferencesSync(undefined, vi.fn(), "alice");
    expect(readAlwaysUseWorktree()).toBe(true);
    expect(localStorage.getItem("omnigent:always-use-worktree")).toBe("true");
  });

  it("clears the prior owner's legacy worktree opt-in on an older-server switch", async () => {
    localStorage.setItem("omnigent:always-use-worktree", "true");
    localStorage.setItem("omnigent:user-preferences-owner", "server-a:alice");
    await initializeUserPreferencesSync(undefined, vi.fn(), "bob", "server-a");
    expect(readAlwaysUseWorktree()).toBe(false);
    expect(localStorage.getItem("omnigent:always-use-worktree")).toBeNull();
  });
  it("retries migration after a first initialization failure", async () => {
    vi.useFakeTimers();
    localStorage.setItem("omnigent:always-use-worktree", "true");
    await initializeUserPreferencesSync(
      null,
      vi.fn().mockResolvedValue(new Response(null, { status: 503 })),
      "alice",
    );
    expect(localStorage.getItem("omnigent:always-use-worktree")).toBe("true");
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    await vi.advanceTimersByTimeAsync(1000);
    expect(readAlwaysUseWorktree()).toBe(true);
    expect(fetcher).toHaveBeenCalledWith(
      "/v1/me/preferences/worktree_defaults",
      expect.objectContaining({ body: JSON.stringify({ value: { alwaysUseWorktree: true } }) }),
    );
  });
  it("migrates a legacy worktree opt-in once even for an existing server envelope", async () => {
    vi.useFakeTimers();
    localStorage.setItem("omnigent:always-use-worktree", "true");
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    expect(readAlwaysUseWorktree()).toBe(true);
    await vi.advanceTimersByTimeAsync(1000);
    expect(fetcher).toHaveBeenCalledWith(
      "/v1/me/preferences/worktree_defaults",
      expect.objectContaining({ body: JSON.stringify({ value: { alwaysUseWorktree: true } }) }),
    );
    expect(localStorage.getItem("omnigent:always-use-worktree")).toBeNull();
    fetcher.mockClear();
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          worktree_defaults: { alwaysUseWorktree: false },
        },
      },
      fetcher,
      "alice",
    );
    await vi.advanceTimersByTimeAsync(1000);
    expect(readAlwaysUseWorktree()).toBe(false);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("uses the server worktree choice and syncs an explicit opt-out", async () => {
    vi.useFakeTimers();
    localStorage.setItem("omnigent:always-use-worktree", "true");
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          worktree_defaults: { alwaysUseWorktree: true },
        },
      },
      fetcher,
      "alice",
    );
    expect(readAlwaysUseWorktree()).toBe(true);
    writeAlwaysUseWorktree(false);
    await vi.advanceTimersByTimeAsync(1000);
    expect(fetcher).toHaveBeenCalledWith(
      "/v1/me/preferences/worktree_defaults",
      expect.objectContaining({ body: JSON.stringify({ value: { alwaysUseWorktree: false } }) }),
    );
  });

  it("does not migrate a previous account's device-only worktree opt-in", async () => {
    vi.useFakeTimers();
    localStorage.setItem("omnigent:user-preferences-owner", "__default__:alice");
    localStorage.setItem("omnigent:always-use-worktree", "true");
    const fetcher = vi.fn();
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "bob");
    await vi.advanceTimersByTimeAsync(1000);
    expect(readAlwaysUseWorktree()).toBe(false);
    expect(fetcher).not.toHaveBeenCalled();
  });
  it("does nothing when an older Server omits the preferences field", async () => {
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    const fetcher = vi.fn();
    await initializeUserPreferencesSync(undefined, fetcher);
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBe("compact");
    expect(localStorage.getItem("omnigent:user-preferences-owner")).toBe("__default__:__local__");
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("does not seed a new Server from an older Server's local preferences", async () => {
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    await initializeUserPreferencesSync(undefined, vi.fn(), "alice", "server-a");
    const serverB = vi.fn().mockResolvedValue(Response.json({ version: 1, settings: {} }));

    await initializeUserPreferencesSync(null, serverB, "alice", "server-b");

    expect(serverB).toHaveBeenCalledWith(
      "/v1/me/preferences",
      expect.objectContaining({ body: JSON.stringify({ version: 1, settings: {} }) }),
    );
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBeNull();
    expect(localStorage.getItem("omnigent:user-preferences-owner")).toBe("server-b:alice");
  });

  it("downgrades an unrecognized preferences envelope to device-only behavior", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn();
    await initializeUserPreferencesSync({ version: 2, settings: {} }, fetcher, "alice", "server-a");

    queueUserPreferencePatch("context_indicator", "compact");
    await vi.advanceTimersByTimeAsync(500);

    expect(fetcher).not.toHaveBeenCalled();
    expect(localStorage.getItem("omnigent:user-preferences-owner")).toBe("server-a:alice");
  });

  it("collects and hydrates the Agent badge namespace", async () => {
    const badgePreferences = {
      version: 1,
      enabled: false,
      entries: {
        "agent-a": { label: "A", borderColor: "#123456", textColor: "#abcdef" },
      },
    };
    localStorage.setItem("omnigent:agent-badge-preferences", JSON.stringify(badgePreferences));
    expect(collectLocalUserPreferences().settings.agent_badges).toEqual(badgePreferences);

    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: { agent_badges: { ...badgePreferences, enabled: true } },
      },
      vi.fn(),
    );

    expect(JSON.parse(localStorage.getItem("omnigent:agent-badge-preferences") ?? "null")).toEqual({
      ...badgePreferences,
      enabled: true,
    });
  });

  it("collects, patches, and hydrates the Approval timeout namespace", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    const custom = {
      timeoutMinutes: 45,
      stopTurn: false,
      asyncApprovals: false,
    };
    writeApprovalTimeoutPreferences(custom);
    const saved = readApprovalTimeoutPreferences();
    expect(saved.timeoutMinutes).toBe(45);
    expect(saved.stopTurn).toBe(false);
    expect(saved.asyncApprovals).toBe(false);
    expect(saved.policy.timeout_minutes).toBe(45);
    await vi.advanceTimersByTimeAsync(251);
    expect(collectLocalUserPreferences().settings.approval_timeout).toEqual(saved);
    expect(fetcher).toHaveBeenCalledWith(
      "/v1/me/preferences/approval_timeout",
      expect.objectContaining({
        method: "PATCH",
        body: JSON.stringify({ value: saved }),
      }),
    );

    writeApprovalTimeoutPreferences({ timeoutMinutes: 60, stopTurn: true, asyncApprovals: true });
    await vi.advanceTimersByTimeAsync(500);
    expect(localStorage.getItem("omnigent:approval-timeout")).toBeNull();
    expect(fetcher).toHaveBeenLastCalledWith(
      "/v1/me/preferences/approval_timeout",
      expect.objectContaining({ body: JSON.stringify({ value: null }) }),
    );

    resetUserPreferencesSyncForTests();
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          approval_timeout: {
            timeoutMinutes: 5,
            stopTurn: false,
            policy: { advice_source: "model", c4_redacted_advice: true },
          },
        },
      },
      vi.fn(),
      "alice",
    );
    const hydrated = readApprovalTimeoutPreferences();
    expect(hydrated.timeoutMinutes).toBe(30);
    expect(hydrated.stopTurn).toBe(false);
    expect(hydrated.asyncApprovals).toBe(true);
    expect(hydrated.policy.advice_source).toBe("model");
    expect(hydrated.policy.c4_redacted_advice).toBe(true);
    expect(hydrated.policy.classes.C4.degree).toBe("advise");
  });

  it("collects and hydrates the Agent pins namespace", async () => {
    const pins = { ids: ["ag_polly", "ca_reviewer"] };
    localStorage.setItem("omnigent:agent-pins", JSON.stringify(pins));
    expect(collectLocalUserPreferences().settings.agent_pins).toEqual(pins);

    await initializeUserPreferencesSync(
      { version: 1, settings: { agent_pins: { ids: ["ca_reviewer"] } } },
      vi.fn(),
    );

    expect(JSON.parse(localStorage.getItem("omnigent:agent-pins") ?? "null")).toEqual({
      ids: ["ca_reviewer"],
    });
  });

  it("collects and hydrates the calling-defaults namespaces", async () => {
    const callingDefaults = {
      "host-1": { codex: { model: "gpt-6-sol", effort: "high" } },
    };
    const callingLast = {
      enabled: true,
      "p:abc": { "host-1": { last_agent_id: "codex-sdk", agents: {} } },
    };
    localStorage.setItem("omnigent:calling-defaults", JSON.stringify(callingDefaults));
    localStorage.setItem("omnigent:calling-last", JSON.stringify(callingLast));
    expect(collectLocalUserPreferences().settings.calling_defaults).toEqual(callingDefaults);
    expect(collectLocalUserPreferences().settings.calling_last).toEqual(callingLast);

    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: { calling_defaults: { "host-2": {} }, calling_last: { enabled: false } },
      },
      vi.fn(),
    );

    expect(JSON.parse(localStorage.getItem("omnigent:calling-defaults") ?? "null")).toEqual({
      "host-2": {},
    });
    expect(JSON.parse(localStorage.getItem("omnigent:calling-last") ?? "null")).toEqual({
      enabled: false,
    });
  });

  it("keeps a legacy offline calling-default draft without replaying over the server", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    const server = { "host-1": { codex: { model: "current-model" } } };
    await initializeUserPreferencesSync(
      { version: 1, settings: { calling_defaults: server } },
      fetcher,
      "alice",
    );
    const draft = { "host-1": { codex: { model: "older-model", effort: "high" } } };
    queueUserPreferencePatch("calling_defaults", draft);
    await initializeUserPreferencesSync(
      { version: 1, settings: { calling_defaults: server } },
      fetcher,
      "alice",
    );
    await vi.runOnlyPendingTimersAsync();
    expect(readLegacyCallingDefaultsDrafts()).toEqual([draft]);
    expect(isUserPreferenceNamespaceDirty("calling_defaults")).toBe(false);
    expect(JSON.parse(localStorage.getItem("omnigent:calling-defaults") ?? "null")).toEqual(server);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("patches and hydrates the keep-warm namespace", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    const preferences = {
      default: KEEP_WARM_DEFAULTS.default,
      agents: {
        "claude-native-ui": { main: true, child: true, intervalSeconds: 3300, maxSeconds: 14400 },
      },
      hostOfflineArchiveSeconds: 7200,
    };
    writeKeepWarmPreferences(preferences, [{ id: "claude-native-ui", harness: "claude-native" }]);
    await vi.advanceTimersByTimeAsync(251);

    expect(collectLocalUserPreferences().settings.keep_warm).toEqual(preferences);
    expect(fetcher.mock.calls.filter(([url]) => url === "/v1/me/preferences/keep_warm")).toEqual([
      [
        "/v1/me/preferences/keep_warm",
        expect.objectContaining({ method: "PATCH", body: JSON.stringify({ value: preferences }) }),
      ],
    ]);

    resetUserPreferencesSyncForTests();
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: { keep_warm: { ...preferences, hostOfflineArchiveSeconds: 3600 } },
      },
      vi.fn(),
      "alice",
    );

    expect(JSON.parse(localStorage.getItem(KEEP_WARM_STORAGE_KEY) ?? "null")).toEqual({
      ...preferences,
      hostOfflineArchiveSeconds: 3600,
    });
    expect(JSON.parse(localStorage.getItem(KEEP_WARM_STORAGE_KEY) ?? "null").default).toEqual(
      KEEP_WARM_DEFAULTS.default,
    );
  });

  it("announces an acknowledged patch with its namespace", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    const listener = vi.fn();
    window.addEventListener(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, listener);

    writeKeepWarmPreferences(
      {
        default: KEEP_WARM_DEFAULTS.default,
        agents: {
          "claude-native-ui": {
            main: true,
            child: false,
            intervalSeconds: 3300,
            maxSeconds: 14400,
            coldAfterSeconds: 0,
          },
        },
        hostOfflineArchiveSeconds: 14400,
      },
      [{ id: "claude-native-ui", harness: "claude-native" }],
    );
    await vi.advanceTimersByTimeAsync(500);

    expect(listener).toHaveBeenCalledWith(
      expect.objectContaining({ detail: { namespace: "keep_warm" } }),
    );
    window.removeEventListener(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, listener);
  });

  it("cancels queued sync when switching to an older Server", async () => {
    vi.useFakeTimers();
    const currentServer = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, currentServer, "alice");
    queueUserPreferencePatch("context_indicator", "compact");

    const oldServer = vi.fn();
    await initializeUserPreferencesSync(undefined, oldServer, "alice");
    await vi.advanceTimersByTimeAsync(500);
    queueUserPreferencePatch("context_indicator", "compact");
    await vi.advanceTimersByTimeAsync(500);

    expect(currentServer).not.toHaveBeenCalled();
    expect(oldServer).not.toHaveBeenCalled();
  });

  it("uploads existing local preferences exactly when the user has no server value", async () => {
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    const fetcher = vi
      .fn()
      .mockResolvedValue(Response.json({ version: 1, settings: { context_indicator: "compact" } }));
    await initializeUserPreferencesSync(null, fetcher, "alice");
    expect(fetcher).toHaveBeenCalledWith(
      "/v1/me/preferences",
      expect.objectContaining({
        method: "PUT",
        body: JSON.stringify(collectLocalUserPreferences()),
      }),
    );
    expect(localStorage.getItem("omnigent:user-preferences-owner")).toBe("__default__:alice");
  });

  it("does not seed a new account from another user's local cache", async () => {
    localStorage.setItem("omnigent:user-preferences-owner", "__default__:alice");
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    const fetcher = vi.fn().mockResolvedValue(Response.json({ version: 1, settings: {} }));
    await initializeUserPreferencesSync(null, fetcher, "bob");
    expect(fetcher).toHaveBeenCalledWith(
      "/v1/me/preferences",
      expect.objectContaining({
        body: JSON.stringify({ version: 1, settings: {} }),
      }),
    );
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBeNull();
    expect(localStorage.getItem("omnigent:user-preferences-owner")).toBe("__default__:bob");
  });

  it("clears another scope's local values even when initialization fails", async () => {
    localStorage.setItem("omnigent:user-preferences-owner", "server-a:alice");
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 503 }));

    await initializeUserPreferencesSync(null, fetcher, "alice", "server-b");

    expect(fetcher).toHaveBeenCalledWith(
      "/v1/me/preferences",
      expect.objectContaining({
        body: JSON.stringify({ version: 1, settings: {} }),
      }),
    );
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBeNull();
    expect(localStorage.getItem("omnigent:user-preferences-owner")).toBe("server-b:alice");
  });

  it("hydrates the persisted winner after a racing first-device initialization", async () => {
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    const fetcher = vi
      .fn()
      .mockResolvedValue(Response.json({ version: 1, settings: { context_indicator: null } }));
    await initializeUserPreferencesSync(null, fetcher, "alice");
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBeNull();
  });

  it("lets the server win while retaining device-only assistant position", async () => {
    localStorage.setItem(
      "omnigent:mobile-assistant-preferences",
      JSON.stringify({ version: 2, enabled: true, buttons: [], position: { x: 0.2, y: 0.8 } }),
    );
    const fetcher = vi.fn();
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          context_indicator: "compact",
          mobile_assistant: { version: 2, enabled: false, buttons: [{ id: "one" }] },
        },
      },
      fetcher,
    );
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBe("compact");
    expect(JSON.parse(localStorage.getItem("omnigent:mobile-assistant-preferences")!)).toEqual({
      version: 2,
      enabled: false,
      buttons: [{ id: "one" }],
      position: { x: 0.2, y: 0.8 },
    });
    expect(JSON.parse(localStorage.getItem("omnigent:mobile-assistant-device-state")!)).toEqual({
      position: { x: 0.2, y: 0.8 },
    });
  });

  it("syncs both mobile key sets and row switches while keeping placement local", async () => {
    const value = {
      version: 2,
      chatActionsRevision: 1,
      enabled: true,
      buttons: [],
      terminalButtons: [{ id: "ctrl", label: "Ctrl", kind: "modifier", modifier: "ctrl" }],
      terminalKeysEnabled: false,
      terminalSecondRow: false,
    };
    localStorage.setItem(
      "omnigent:mobile-assistant-preferences",
      JSON.stringify({ ...value, position: { x: 0.2, y: 0.8 } }),
    );
    expect(collectLocalUserPreferences().settings.mobile_assistant).toEqual(value);
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: value } },
      vi.fn(),
    );
    expect(JSON.parse(localStorage.getItem("omnigent:mobile-assistant-preferences")!)).toEqual({
      ...value,
      position: { x: 0.2, y: 0.8 },
    });
  });

  it("retains device-only assistant placement when the user has no assistant namespace", async () => {
    localStorage.setItem(
      "omnigent:mobile-assistant-preferences",
      JSON.stringify({
        version: 2,
        enabled: true,
        buttons: [],
        dock: { edge: "right", offset: 0.4 },
      }),
    );
    await initializeUserPreferencesSync({ version: 1, settings: {} }, vi.fn(), "alice");
    expect(localStorage.getItem("omnigent:mobile-assistant-preferences")).toBeNull();
    expect(JSON.parse(localStorage.getItem("omnigent:mobile-assistant-device-state")!)).toEqual({
      dock: { edge: "right", offset: 0.4 },
    });
  });

  it("ignores device-only assistant placement received from the Server", async () => {
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          mobile_assistant: {
            version: 2,
            enabled: true,
            buttons: [],
            dock: { edge: "left", offset: 0.25 },
            position: { x: 0.1, y: 0.2 },
          },
        },
      },
      vi.fn(),
    );

    expect(JSON.parse(localStorage.getItem("omnigent:mobile-assistant-preferences")!)).toEqual({
      version: 2,
      enabled: true,
      buttons: [],
    });
    expect(localStorage.getItem("omnigent:mobile-assistant-device-state")).toBeNull();
  });

  it("keeps the latest local assistant placement across later hydration", async () => {
    localStorage.setItem(
      "omnigent:mobile-assistant-preferences",
      JSON.stringify({ version: 2, enabled: true, buttons: [], position: { x: 0.2, y: 0.8 } }),
    );
    const serverEnvelope = {
      version: 1 as const,
      settings: { mobile_assistant: { version: 2, enabled: false, buttons: [] } },
    };
    await initializeUserPreferencesSync(serverEnvelope, vi.fn(), "alice");
    localStorage.setItem(
      "omnigent:mobile-assistant-preferences",
      JSON.stringify({ version: 2, enabled: false, buttons: [], position: { x: 0.6, y: 0.4 } }),
    );

    await initializeUserPreferencesSync(serverEnvelope, vi.fn(), "alice");

    expect(JSON.parse(localStorage.getItem("omnigent:mobile-assistant-preferences")!)).toEqual({
      version: 2,
      enabled: false,
      buttons: [],
      position: { x: 0.6, y: 0.4 },
    });
    expect(JSON.parse(localStorage.getItem("omnigent:mobile-assistant-device-state")!)).toEqual({
      position: { x: 0.6, y: 0.4 },
    });
  });

  it("debounces independent namespace patches", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher);
    queueUserPreferencePatch("usage_context", { version: 1, showCodexRateLimits: false });
    queueUserPreferencePatch("usage_context", { version: 1, showCodexRateLimits: true });
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher).toHaveBeenCalledWith(
      "/v1/me/preferences/usage_context",
      expect.objectContaining({
        method: "PATCH",
        body: JSON.stringify({ value: { version: 1, showCodexRateLimits: true } }),
      }),
    );
  });

  it("coalesces host colour picks into a per-host delta patch with an auto reset", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    patchHostColor("h1", "blue");
    patchHostColor("h2", "green");
    await vi.advanceTimersByTimeAsync(251);

    const hostColorPatches = fetcher.mock.calls.filter(
      ([url]) => url === "/v1/me/preferences/host_colors",
    );
    expect(hostColorPatches).toHaveLength(1);
    expect(fetcher).toHaveBeenLastCalledWith(
      "/v1/me/preferences/host_colors",
      expect.objectContaining({
        method: "PATCH",
        body: JSON.stringify({ value: { h1: "blue", h2: "green" } }),
      }),
    );

    // A pick then a reset of the same host sends only that host's delta
    // ("auto" tombstone), leaving sibling keys in local storage untouched.
    patchHostColor("h3", "red");
    patchHostColor("h3", null);
    await vi.advanceTimersByTimeAsync(251);

    expect(fetcher.mock.calls.at(-1)?.[1]).toEqual(
      expect.objectContaining({
        body: JSON.stringify({ value: { h3: "auto" } }),
      }),
    );
    expect(readHostColorPreferences()).toEqual({ h1: "blue", h2: "green", h3: "auto" });
  });

  it("preserves concurrent different-host edits across devices and isolates accounts", async () => {
    vi.useFakeTimers();
    let server: Record<string, string> = {};
    const fetcher = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "PATCH") {
        server = { ...server, ...(JSON.parse(String(init.body)).value as Record<string, string>) };
        return Response.json({ version: 1, settings: { host_colors: { ...server } } });
      }
      return Response.json({
        user_id: "alice",
        preferences: { version: 1, settings: { host_colors: { ...server } } },
      });
    });
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    patchHostColor("h1", "blue");
    patchHostColor("h2", "green");
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher.mock.calls.at(-1)?.[1]).toEqual(
      expect.objectContaining({
        body: JSON.stringify({ value: { h1: "blue", h2: "green" } }),
      }),
    );

    // Another device edits h1 concurrently without this device refreshing first;
    // editing h2 here sends only h2 and hydrates h1: "red" from the PATCH envelope.
    server = { ...server, h1: "red" };
    patchHostColor("h2", "purple");
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher.mock.calls.at(-1)?.[1]).toEqual(
      expect.objectContaining({
        body: JSON.stringify({ value: { h2: "purple" } }),
      }),
    );
    expect(readHostColorPreferences()).toEqual({ h1: "red", h2: "purple" });

    // A different account's scope has no colours; the previous account's
    // keys must not ride along with the next edit.
    server = {};
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "bob");
    patchHostColor("h3", "orange");
    await vi.advanceTimersByTimeAsync(251);
    expect(fetcher.mock.calls.at(-1)?.[1]).toEqual(
      expect.objectContaining({
        body: JSON.stringify({ value: { h3: "orange" } }),
      }),
    );
  });

  it("serializes overlapping patches so the latest value is persisted last", async () => {
    vi.useFakeTimers();
    let resolveFirst!: (response: Response) => void;
    let resolveSecond!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveFirst = resolve;
        }),
      )
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveSecond = resolve;
        }),
      );
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    queueUserPreferencePatch("context_indicator", "compact");
    await vi.advanceTimersByTimeAsync(251);

    localStorage.removeItem("omnigent:context-indicator-mode");
    queueUserPreferencePatch("context_indicator", null);
    await vi.advanceTimersByTimeAsync(251);

    expect(fetcher).toHaveBeenCalledTimes(1);
    resolveFirst(new Response(null, { status: 200 }));
    await vi.runOnlyPendingTimersAsync();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls.map((call) => (call[1] as RequestInit).body)).toEqual([
      JSON.stringify({ value: "compact" }),
      JSON.stringify({ value: null }),
    ]);
    expect(localStorage.getItem("omnigent:user-preferences-dirty")).not.toBeNull();

    resolveSecond(new Response(null, { status: 200 }));
    await Promise.resolve();
    expect(localStorage.getItem("omnigent:user-preferences-dirty")).toBeNull();
  });

  it("retries an unacknowledged patch and clears its durable dirty marker", async () => {
    vi.useFakeTimers();
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    localStorage.setItem(
      "omnigent:usage-context-preferences",
      JSON.stringify({ version: 1, showCodexRateLimits: true }),
    );
    queueUserPreferencePatch("usage_context", {
      version: 1,
      showCodexRateLimits: true,
    });
    await vi.advanceTimersByTimeAsync(251);
    await vi.runOnlyPendingTimersAsync();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(localStorage.getItem("omnigent:user-preferences-dirty")).toBeNull();
  });

  it("still retries a 500 patch as before", async () => {
    vi.useFakeTimers();
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 500 }))
      .mockResolvedValueOnce(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    queueUserPreferencePatch("usage_context", { version: 1, showCodexRateLimits: true });
    await vi.advanceTimersByTimeAsync(251);
    await vi.runOnlyPendingTimersAsync();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(localStorage.getItem("omnigent:user-preferences-dirty")).toBeNull();
  });

  it("treats a 422 namespace patch as permanent and restores the Server value", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 422 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { usage_context: { version: 1, showCodexRateLimits: true } } },
      fetcher,
      "alice",
    );
    const rejected = vi.fn();
    window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected);

    localStorage.setItem(
      "omnigent:usage-context-preferences",
      JSON.stringify({ version: 1, showCodexRateLimits: false }),
    );
    queueUserPreferencePatch("usage_context", { version: 1, showCodexRateLimits: false });
    await vi.advanceTimersByTimeAsync(251);
    await vi.advanceTimersByTimeAsync(60_000);

    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(rejected).toHaveBeenCalledWith(
      expect.objectContaining({ detail: { namespace: "usage_context", status: 422 } }),
    );
    expect(localStorage.getItem("omnigent:user-preferences-dirty")).toBeNull();
    expect(JSON.parse(localStorage.getItem("omnigent:usage-context-preferences")!)).toEqual({
      version: 1,
      showCodexRateLimits: true,
    });
    window.removeEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected);
  });

  it("restores the last acknowledged value when a later patch is rejected", async () => {
    vi.useFakeTimers();
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 200 }))
      .mockResolvedValueOnce(new Response(null, { status: 422 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    const saved = { version: 1, showCodexRateLimits: false };
    localStorage.setItem("omnigent:usage-context-preferences", JSON.stringify(saved));
    queueUserPreferencePatch("usage_context", saved);
    await vi.advanceTimersByTimeAsync(251);

    const rejected = { version: 1, showCodexRateLimits: true };
    localStorage.setItem("omnigent:usage-context-preferences", JSON.stringify(rejected));
    queueUserPreferencePatch("usage_context", rejected);
    await vi.advanceTimersByTimeAsync(251);

    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(JSON.parse(localStorage.getItem("omnigent:usage-context-preferences")!)).toEqual(saved);
  });

  it("keeps a newer queued edit when the in-flight patch is rejected", async () => {
    vi.useFakeTimers();
    let resolveFirst!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveFirst = resolve;
        }),
      )
      .mockResolvedValueOnce(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    const first = { version: 1, showCodexRateLimits: false };
    localStorage.setItem("omnigent:usage-context-preferences", JSON.stringify(first));
    queueUserPreferencePatch("usage_context", first);
    await vi.advanceTimersByTimeAsync(251);

    const second = { version: 1, showCodexRateLimits: true };
    localStorage.setItem("omnigent:usage-context-preferences", JSON.stringify(second));
    queueUserPreferencePatch("usage_context", second);
    await vi.advanceTimersByTimeAsync(251);

    expect(fetcher).toHaveBeenCalledTimes(1);
    resolveFirst(new Response(null, { status: 422 }));
    await vi.runOnlyPendingTimersAsync();

    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls.map((call) => (call[1] as RequestInit).body)).toEqual([
      JSON.stringify({ value: first }),
      JSON.stringify({ value: second }),
    ]);
    expect(JSON.parse(localStorage.getItem("omnigent:usage-context-preferences")!)).toEqual(second);

    await vi.advanceTimersByTimeAsync(0);
    expect(localStorage.getItem("omnigent:user-preferences-dirty")).toBeNull();
  });

  it("sends the newest edit when a rejected patch had both a queued and a pending edit behind it", async () => {
    vi.useFakeTimers();
    let resolveFirst!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveFirst = resolve;
        }),
      )
      .mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    const key = "omnigent:usage-context-preferences";
    const edit = (value: object) => {
      localStorage.setItem(key, JSON.stringify(value));
      queueUserPreferencePatch("usage_context", value);
    };

    const first = { version: 1, showCodexRateLimits: false };
    edit(first);
    await vi.advanceTimersByTimeAsync(251);
    edit({ version: 1, showCodexRateLimits: true });
    await vi.advanceTimersByTimeAsync(251);
    const third = { version: 1, showCodexRateLimits: true, showClaudeRateLimits: false };
    edit(third);

    expect(fetcher).toHaveBeenCalledTimes(1);
    resolveFirst(new Response(null, { status: 422 }));
    await vi.runOnlyPendingTimersAsync();
    await vi.runOnlyPendingTimersAsync();

    expect(fetcher.mock.calls.map((call) => (call[1] as RequestInit).body)).toEqual([
      JSON.stringify({ value: first }),
      JSON.stringify({ value: third }),
    ]);
    expect(JSON.parse(localStorage.getItem(key)!)).toEqual(third);
    expect(localStorage.getItem("omnigent:user-preferences-dirty")).toBeNull();
  });

  it("cancels a pending account patch when the resolved user changes", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    queueUserPreferencePatch("context_indicator", "compact");
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "bob");
    await vi.advanceTimersByTimeAsync(500);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("cancels pending writes when the same owner switches servers", async () => {
    vi.useFakeTimers();
    const serverA = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    const serverB = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, serverA, "alice", "server-a");
    queueUserPreferencePatch("context_indicator", "compact");

    await initializeUserPreferencesSync({ version: 1, settings: {} }, serverB, "alice", "server-b");
    await vi.advanceTimersByTimeAsync(500);

    expect(serverA).not.toHaveBeenCalled();
    expect(serverB).not.toHaveBeenCalled();
  });

  it("retains an offline edit across A to B to A using the stable Server id", async () => {
    vi.useFakeTimers();
    const serverAFirst = vi.fn().mockResolvedValue(new Response(null, { status: 503 }));
    const serverB = vi.fn();
    const serverAReturn = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: {} },
      serverAFirst,
      "alice",
      "server-a",
      "server-a:connection-1",
    );
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    queueUserPreferencePatch("context_indicator", "compact");
    await vi.advanceTimersByTimeAsync(251);
    expect(serverAFirst).toHaveBeenCalledTimes(1);

    await initializeUserPreferencesSync(
      { version: 1, settings: {} },
      serverB,
      "alice",
      "server-b",
      "server-b:connection-1",
    );
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBeNull();
    await initializeUserPreferencesSync(
      { version: 1, settings: {} },
      serverAReturn,
      "alice",
      "server-a",
      "server-a:connection-2",
    );
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBe("compact");
    await vi.advanceTimersByTimeAsync(251);

    expect(serverB).not.toHaveBeenCalled();
    expect(serverAReturn).toHaveBeenCalledWith(
      "/v1/me/preferences/context_indicator",
      expect.objectContaining({ body: JSON.stringify({ value: "compact" }) }),
    );
    expect(localStorage.getItem("omnigent:user-preferences-dirty")).toBeNull();
  });

  it("recovers an offline edit after a reload on the same stable Server", async () => {
    vi.useFakeTimers();
    const beforeReload = vi.fn().mockResolvedValue(new Response(null, { status: 503 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: {} },
      beforeReload,
      "alice",
      "server-a",
      "server-a:connection-1",
    );
    localStorage.setItem("omnigent:context-indicator-mode", "compact");
    queueUserPreferencePatch("context_indicator", "compact");
    await vi.advanceTimersByTimeAsync(251);

    resetUserPreferencesSyncForTests();
    const afterReload = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: {} },
      afterReload,
      "alice",
      "server-a",
      "server-a:connection-2",
    );
    await vi.advanceTimersByTimeAsync(251);

    expect(afterReload).toHaveBeenCalledWith(
      "/v1/me/preferences/context_indicator",
      expect.objectContaining({ body: JSON.stringify({ value: "compact" }) }),
    );
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBe("compact");
    expect(localStorage.getItem("omnigent:user-preferences-dirty-values")).toBeNull();
  });

  it("ignores a delayed foreground refresh from the previous server", async () => {
    let resolveA!: (response: Response) => void;
    const serverA = vi.fn().mockReturnValue(
      new Promise<Response>((resolve) => {
        resolveA = resolve;
      }),
    );
    const serverB = vi.fn();
    await initializeUserPreferencesSync(
      { version: 1, settings: { context_indicator: "compact" } },
      serverA,
      "alice",
      "server-a",
    );
    const refresh = refreshUserPreferencesFromServer();
    await initializeUserPreferencesSync(
      { version: 1, settings: { context_indicator: "compact" } },
      serverB,
      "alice",
      "server-b",
    );

    resolveA(
      Response.json({
        user_id: "alice",
        preferences: { version: 1, settings: { context_indicator: null } },
      }),
    );
    await refresh;

    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBe("compact");
  });

  it("refreshes server settings when a long-lived client returns to the foreground", async () => {
    const fetcher = vi.fn().mockResolvedValue(
      Response.json({
        user_id: "alice",
        preferences: { version: 1, settings: {} },
      }),
    );
    await initializeUserPreferencesSync(
      { version: 1, settings: { context_indicator: "compact" } },
      fetcher,
      "alice",
    );
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBe("compact");

    await refreshUserPreferencesFromServer();

    expect(fetcher).toHaveBeenCalledWith("/v1/me", { cache: "no-store" });
    expect(localStorage.getItem("omnigent:context-indicator-mode")).toBeNull();
  });
});

it("hydrates the voice namespace and refreshes it from another device", async () => {
  const changed = vi.fn();
  window.addEventListener("omnigent:voice-input-changed", changed);
  const fetcher = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        user_id: "alice",
        preferences: {
          version: 1,
          settings: { voice_input: { words: "updated words", mode: "manual" } },
        },
      }),
      { status: 200 },
    ),
  );
  await initializeUserPreferencesSync(
    { version: 1, settings: { voice_input: { words: "initial words" } } },
    fetcher,
    "alice",
  );
  expect(JSON.parse(localStorage.getItem("omnigent:voice-input")!)).toEqual({
    words: "initial words",
  });
  await refreshUserPreferencesFromServer();
  expect(JSON.parse(localStorage.getItem("omnigent:voice-input")!)).toEqual({
    words: "updated words",
    mode: "manual",
  });
  expect(changed).toHaveBeenCalled();
  window.removeEventListener("omnigent:voice-input-changed", changed);
});

describe("phone session menu pins", () => {
  /** A terminal-bearing mobile_assistant value, as the account holds it. */
  function mobileValue() {
    const terminalBar = defaultTerminalBar();
    const terminalButtons = projectLegacy(terminalBar);
    return {
      version: 2 as const,
      enabled: true,
      buttons: [],
      chatActionsRevision: 1 as const,
      terminalBar,
      terminalButtons,
      terminalSecondRow: true,
      terminalLegacyBasis: legacyFingerprint(terminalButtons, true),
    };
  }

  function requestPath(call: unknown[]): string {
    return String(call[0]);
  }

  /** The `value` a PATCH carried; a GET has no body. */
  function requestValue(call: unknown[]): unknown {
    const body = (call[1] as { body?: unknown } | undefined)?.body;
    return typeof body === "string" ? JSON.parse(body).value : undefined;
  }

  it("carries the pinned rows in a namespace of their own", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn();
    fetcher.mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    toggleMobileMenuPin("files");
    await vi.advanceTimersByTimeAsync(251);

    expect(requestPath(fetcher.mock.calls[0])).toBe("/v1/me/preferences/mobile_menu_pins");
    expect(requestValue(fetcher.mock.calls[0])).toEqual({
      version: 1,
      pinnedMenuItems: ["shells", "files"],
    });
    expect(readMobileMenuPinsPreferences().pinnedMenuItems).toEqual(["shells", "files"]);
  });

  it("keeps the terminal prefs and sends no null when a pin save is pending at refresh", async () => {
    vi.useFakeTimers();
    const terminal = mobileValue();
    const fetcher = vi.fn();
    fetcher.mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input) === "/v1/me") {
        return Response.json(
          {
            user_id: "alice",
            preferences: { version: 1, settings: { mobile_assistant: terminal } },
          },
          { status: 200 },
        );
      }
      return new Response(null, { status: 200 });
    });
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: terminal } },
      fetcher,
      "alice",
    );

    // The pin save is still inside its debounce window when the refetch lands.
    toggleMobileMenuPin("files");
    await refreshUserPreferencesFromServer();
    await vi.advanceTimersByTimeAsync(400);

    const bodies = fetcher.mock.calls
      .filter((call) => typeof (call[1] as { body?: unknown } | undefined)?.body === "string")
      .map((call) => JSON.parse((call[1] as { body: string }).body));
    // The pins are restored as their own object, never as a namespace-wide
    // value that would delete mobile_assistant.
    expect(bodies.some((body) => body.value === null)).toBe(false);
    for (const call of fetcher.mock.calls) {
      const value = requestValue(call);
      if (value === undefined || !JSON.stringify(value).includes("pinnedMenuItems")) continue;
      expect(requestPath(call)).toBe("/v1/me/preferences/mobile_menu_pins");
    }
    expect(readMobileMenuPinsPreferences().pinnedMenuItems).toEqual(["shells", "files"]);
    // The terminal layout this device already had is untouched.
    expect(readMobileAssistantPreferences().terminalBar).toEqual(terminal.terminalBar);
    expect(readMobileAssistantPreferences().terminalButtons).toEqual(terminal.terminalButtons);
    const pinCall = fetcher.mock.calls.find((call) =>
      requestPath(call).endsWith("/mobile_menu_pins"),
    );
    expect(pinCall).toBeDefined();
    expect(requestValue(pinCall!)).toEqual({
      version: 1,
      pinnedMenuItems: ["shells", "files"],
    });
  });

  it("reads the first pin of an empty account back on the next fetch", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn();
    fetcher.mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    toggleMobileMenuPin("files");
    await vi.advanceTimersByTimeAsync(251);
    const sent = requestValue(fetcher.mock.calls[0]);
    expect(sent).toEqual({ version: 1, pinnedMenuItems: ["shells", "files"] });

    // The Server keeps exactly that value; another device — or this one after a
    // reload — must read it as the pins, not fall back to the stock choice.
    localStorage.removeItem(MOBILE_MENU_PINS_STORAGE_KEY);
    fetcher.mockResolvedValueOnce(
      Response.json(
        {
          user_id: "alice",
          preferences: { version: 1, settings: { mobile_menu_pins: sent } },
        },
        { status: 200 },
      ),
    );
    await refreshUserPreferencesFromServer();
    expect(readMobileMenuPinsPreferences().pinnedMenuItems).toEqual(["shells", "files"]);
  });

  it("lands a terminal save queued while a pin save is in flight", async () => {
    vi.useFakeTimers();
    let releasePin!: (response: Response) => void;
    const fetcher = vi.fn();
    fetcher.mockImplementation((input: RequestInfo | URL) => {
      if (String(input).endsWith("/mobile_menu_pins")) {
        return new Promise<Response>((resolve) => {
          releasePin = resolve;
        });
      }
      return Promise.resolve(new Response(null, { status: 200 }));
    });
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: mobileValue() } },
      fetcher,
      "alice",
    );

    toggleMobileMenuPin("files");
    await vi.advanceTimersByTimeAsync(251);
    expect(
      writeTerminalKeyPreferences({ terminalKeyboard: { v: 1, bindings: { next: true } } }),
    ).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);

    // The older pin response arrives after the terminal save was queued.
    releasePin(new Response(null, { status: 200 }));
    await vi.advanceTimersByTimeAsync(400);

    const paths = fetcher.mock.calls.map(requestPath);
    expect(paths).toContain("/v1/me/preferences/mobile_menu_pins");
    expect(paths).toContain("/v1/me/preferences/mobile_assistant");
    const terminalCall = fetcher.mock.calls.find((call) =>
      requestPath(call).endsWith("/mobile_assistant"),
    );
    expect((requestValue(terminalCall!) as { terminalKeyboard: unknown }).terminalKeyboard).toEqual(
      { v: 1, bindings: { next: true } },
    );
  });

  it("does not let a terminal save from a stale device rewrite the pins", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn();
    fetcher.mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          mobile_assistant: mobileValue(),
          mobile_menu_pins: { version: 1, pinnedMenuItems: ["files"] },
        },
      },
      fetcher,
      "alice",
    );

    // This device still holds an older pin list than the account.
    localStorage.setItem(
      MOBILE_MENU_PINS_STORAGE_KEY,
      JSON.stringify({ version: 1, pinnedMenuItems: ["shells"] }),
    );
    expect(writeTerminalKeyPreferences({ terminalKeyboard: { v: 1 } })).toBe("saved");
    await vi.advanceTimersByTimeAsync(251);

    expect(requestValue(fetcher.mock.calls[0])).not.toHaveProperty("pinnedMenuItems");
    expect(fetcher.mock.calls.map(requestPath)).not.toContain(
      "/v1/me/preferences/mobile_menu_pins",
    );
    expect(readMobileMenuPinsPreferences().pinnedMenuItems).toEqual(["shells"]);
  });

  it("syncs prompt_snippets as per-ID deltas under a scoped key without disturbing pins", async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn();
    fetcher.mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    const created = createPromptSnippet({
      abbreviation: "zhd",
      title: "Summary",
      content: "Summarize the diff.",
    });
    expect(created.ok).toBe(true);
    await vi.advanceTimersByTimeAsync(251);

    expect(requestPath(fetcher.mock.calls[0])).toBe("/v1/me/preferences/prompt_snippets");
    expect(requestValue(fetcher.mock.calls[0])).toEqual({
      version: 1,
      upserts: [
        expect.objectContaining({
          abbreviation: "zhd",
          title: "Summary",
          content: "Summarize the diff.",
        }),
      ],
      deletes: [],
    });
    expect(readPromptSnippetPreferences().snippets).toHaveLength(1);
    const scopedKey = getPromptSnippetsStorageKey();
    expect(scopedKey).toBe(`${PROMPT_SNIPPETS_STORAGE_KEY}:__default__:alice`);
    expect(localStorage.getItem(scopedKey)).toContain("Summarize the diff.");
    expect(localStorage.getItem(PROMPT_SNIPPETS_STORAGE_KEY)).toBeNull();
  });

  it("isolates prompt_snippets localStorage cache across accounts and servers", async () => {
    const fetcherA = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          prompt_snippets: {
            version: 1,
            snippets: [
              { id: "alice-1", title: "Alice private", content: "Alice body", updatedAt: 10 },
            ],
          },
        },
      },
      fetcherA,
      "alice",
      "server-a",
    );
    const aliceKey = getPromptSnippetsStorageKey();
    expect(getUserPreferencesScopeKey()).toBe("server-a:alice");
    expect(readPromptSnippetPreferences().snippets.map((s) => s.title)).toEqual(["Alice private"]);

    const fetcherB = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          prompt_snippets: {
            version: 1,
            snippets: [{ id: "bob-1", title: "Bob prompt", content: "Bob body", updatedAt: 20 }],
          },
        },
      },
      fetcherB,
      "bob",
      "server-b",
    );
    const bobKey = getPromptSnippetsStorageKey();
    expect(bobKey).not.toBe(aliceKey);
    expect(readPromptSnippetPreferences().snippets.map((s) => s.title)).toEqual(["Bob prompt"]);
    expect(localStorage.getItem(aliceKey)).toContain("Alice private");
    expect(localStorage.getItem(bobKey)).toContain("Bob prompt");
  });

  it("prevents a stale GET /v1/me started before a PATCH ack from hiding a newly saved snippet", async () => {
    vi.useFakeTimers();
    let resolveStaleGet!: (res: Response) => void;
    let getCount = 0;
    let savedSnippet: unknown = null;

    const fetcher = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/v1/me") {
        getCount += 1;
        if (getCount === 1) {
          return new Promise<Response>((resolve) => {
            resolveStaleGet = resolve;
          });
        }
        return Promise.resolve(
          Response.json({
            user_id: "alice",
            preferences: {
              version: 1,
              settings: {
                prompt_snippets: { version: 1, snippets: savedSnippet ? [savedSnippet] : [] },
              },
            },
          }),
        );
      }
      return Promise.resolve(
        Response.json({
          version: 1,
          settings: {
            prompt_snippets: { version: 1, snippets: savedSnippet ? [savedSnippet] : [] },
          },
        }),
      );
    });

    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    const refreshPromise = refreshUserPreferencesFromServer();

    const created = createPromptSnippet({ abbreviation: "zhd", title: "Fresh", content: "New" });
    expect(created.ok).toBe(true);
    if (!created.ok) return;
    savedSnippet = created.snippet;

    await vi.advanceTimersByTimeAsync(251);
    expect(readPromptSnippetPreferences().snippets.map((s) => s.title)).toEqual(["Fresh"]);

    resolveStaleGet(
      Response.json({
        user_id: "alice",
        preferences: { version: 1, settings: {} },
      }),
    );
    await refreshPromise;
    await vi.advanceTimersByTimeAsync(10);

    expect(readPromptSnippetPreferences().snippets.map((s) => s.title)).toEqual(["Fresh"]);
  });

  it("merges concurrent server snippets returned in PATCH response with a local queued edit", async () => {
    vi.useFakeTimers();
    let releaseFirstPatch!: (res: Response) => void;
    let patchCount = 0;
    const remoteSnippet = {
      id: "remote-phone",
      title: "From phone",
      content: "Phone snippet body",
      updatedAt: 50,
    };

    let firstSnippet!: unknown;
    let secondSnippet!: unknown;

    const fetcher = vi.fn((_input: RequestInfo | URL) => {
      patchCount += 1;
      if (patchCount === 1) {
        return new Promise<Response>((resolve) => {
          releaseFirstPatch = resolve;
        });
      }
      return Promise.resolve(
        Response.json({
          version: 1,
          settings: {
            prompt_snippets: { version: 1, snippets: [secondSnippet, firstSnippet, remoteSnippet] },
          },
        }),
      );
    });

    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    const first = createPromptSnippet({ title: "Local one", content: "Body one" });
    expect(first.ok).toBe(true);
    if (!first.ok) return;
    firstSnippet = first.snippet;

    await vi.advanceTimersByTimeAsync(251);

    const second = createPromptSnippet({ title: "Local two", content: "Body two" });
    expect(second.ok).toBe(true);
    if (!second.ok) return;
    secondSnippet = second.snippet;

    releaseFirstPatch(
      Response.json({
        version: 1,
        settings: {
          prompt_snippets: { version: 1, snippets: [firstSnippet, remoteSnippet] },
        },
      }),
    );
    await vi.advanceTimersByTimeAsync(400);

    expect(patchCount).toBe(2);
    expect(requestValue(fetcher.mock.calls[1]!)).toEqual({
      version: 1,
      upserts: [expect.objectContaining({ title: "Local two" })],
      deletes: [],
    });
    expect(readPromptSnippetPreferences().snippets.map((s) => s.id)).toEqual([
      second.snippet.id,
      first.snippet.id,
      remoteSnippet.id,
    ]);
  });

  it("rolls back prompt_snippets and emits rejection event on HTTP 422", async () => {
    vi.useFakeTimers();
    const serverSnippet = {
      id: "srv-1",
      title: "Server kept",
      content: "Original body",
      updatedAt: 100,
    };
    const fetcher = vi
      .fn()
      .mockResolvedValue(Response.json({ detail: "Prompt limit reached." }, { status: 422 }));
    await initializeUserPreferencesSync(
      { version: 1, settings: { prompt_snippets: { version: 1, snippets: [serverSnippet] } } },
      fetcher,
      "alice",
    );

    const rejectedSpy = vi.fn();
    window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejectedSpy);

    const created = createPromptSnippet({ title: "Rejected", content: "Bad payload" });
    expect(created.ok).toBe(true);
    await vi.advanceTimersByTimeAsync(251);

    expect(readPromptSnippetPreferences().snippets.map((s) => s.id)).toEqual(["srv-1"]);
    expect(isUserPreferenceNamespaceDirty("prompt_snippets")).toBe(false);
    expect(rejectedSpy).toHaveBeenCalledTimes(1);
    const detail = (rejectedSpy.mock.calls[0]![0] as CustomEvent).detail as {
      namespace: string;
      status: number;
      detail: string;
    };
    expect(detail).toMatchObject({
      namespace: "prompt_snippets",
      status: 422,
      detail: "Prompt limit reached.",
    });
    window.removeEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejectedSpy);
  });

  it("hides prompt snippets immediately upon deactivation without affecting task_board scope", async () => {
    const server = {
      version: 1,
      settings: {
        prompt_snippets: {
          version: 1,
          snippets: [{ id: "alice-1", content: "Alice secret prompt", updatedAt: 1 }],
        },
        task_board: { doneMin: 2 },
      },
    };
    await initializeUserPreferencesSync(server, vi.fn(), "alice", "server-a");
    expect(readPromptSnippetPreferences().snippets.map((s) => s.id)).toEqual(["alice-1"]);

    const changed = vi.fn();
    window.addEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, changed);
    deactivateUserPreferencesSync();
    window.removeEventListener(PROMPT_SNIPPETS_CHANGED_EVENT, changed);

    expect(isPromptSnippetsScopeDeactivated()).toBe(true);
    expect(getUserPreferencesScopeKey()).toBe("__deactivated__");
    expect(readPromptSnippetPreferences().snippets).toEqual([]);
    expect(changed).toHaveBeenCalledTimes(1);

    await initializeUserPreferencesSync(
      { version: 1, settings: { prompt_snippets: { version: 1, snippets: [] } } },
      vi.fn(),
      "bob",
      "server-b",
    );
    expect(isPromptSnippetsScopeDeactivated()).toBe(false);
    expect(readPromptSnippetPreferences().snippets).toEqual([]);
  });

  it("skips stale refresh hydration when another tab wrote prompt_snippets while GET was in flight", async () => {
    const initial = { id: "srv-1", content: "Original", updatedAt: 100 };
    const fromTabB = { id: "tab-b-1", content: "Added in Tab B", updatedAt: 200 };
    let resolveGet!: (response: Response) => void;
    const fetcher = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveGet = resolve;
          }),
      )
      .mockResolvedValueOnce(
        Response.json({
          user_id: "alice",
          preferences: {
            version: 1,
            settings: { prompt_snippets: { version: 1, snippets: [fromTabB, initial] } },
          },
        }),
      );

    await initializeUserPreferencesSync(
      { version: 1, settings: { prompt_snippets: { version: 1, snippets: [initial] } } },
      fetcher,
      "alice",
    );
    const refreshPromise = refreshUserPreferencesFromServer();

    const scopeKey = getPromptSnippetsStorageKey();
    localStorage.setItem(scopeKey, JSON.stringify({ version: 1, snippets: [fromTabB, initial] }));
    localStorage.setItem("omnigent:prompt-snippets-write-gen:__default__:alice", "tab-b-gen-2");

    resolveGet(
      Response.json({
        user_id: "alice",
        preferences: {
          version: 1,
          settings: { prompt_snippets: { version: 1, snippets: [initial] } },
        },
      }),
    );
    await refreshPromise;

    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(readPromptSnippetPreferences().snippets.map((s) => s.id)).toEqual(["tab-b-1", "srv-1"]);
  });

  it("retains draft B recovery across an overlapping ACK for draft A before draft B receives 422", async () => {
    vi.useFakeTimers();
    let releasePatchA!: (response: Response) => void;
    let callNum = 0;
    let snippetA!: unknown;
    const fetcher = vi.fn((_input: RequestInfo | URL) => {
      callNum += 1;
      if (callNum === 1) {
        return new Promise<Response>((resolve) => {
          releasePatchA = resolve;
        });
      }
      return Promise.resolve(Response.json({ detail: "Draft B rejected." }, { status: 422 }));
    });
    const rejections: PromptSnippetSyncRejection[] = [];
    const unsubscribe = subscribePromptSnippetSyncRejection((item) => rejections.push(item));
    try {
      await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
      const a = createPromptSnippet({ abbreviation: "aa", content: "Content A" });
      expect(a.ok).toBe(true);
      if (!a.ok) return;
      snippetA = a.snippet;

      await vi.advanceTimersByTimeAsync(251);

      const b = createPromptSnippet({ abbreviation: "bb", content: "Content B" });
      expect(b.ok).toBe(true);

      releasePatchA(
        Response.json({
          version: 1,
          settings: { prompt_snippets: { version: 1, snippets: [snippetA] } },
        }),
      );
      await vi.advanceTimersByTimeAsync(400);

      expect(callNum).toBe(2);
      expect(rejections).toHaveLength(1);
      expect(rejections[0]?.message).toBe("Draft B rejected.");
      expect(rejections[0]?.rejectedDraft?.content).toBe("Content B");
      expect(readPromptSnippetPreferences().snippets.map((s) => s.abbreviation)).toEqual(["aa"]);
    } finally {
      unsubscribe();
    }
  });

  it("merges host_badges per host and file_browser top-level keys without overwriting concurrent edits", async () => {
    vi.useFakeTimers();
    let serverBadges: Record<string, unknown> = {
      "host-remote": { pattern: "dotted", label: "RM" },
    };
    let serverFileBrowser: Record<string, unknown> = {
      aliases: { "host:host-remote:/data/shared": "Remote Shared" },
    };
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : String(input);
      if (url === "/v1/me/preferences/host_badges" && init?.method === "PATCH") {
        const val = JSON.parse(String(init.body)).value as Record<string, unknown>;
        serverBadges = { ...serverBadges, ...val };
        return Response.json({ version: 1, settings: { host_badges: { ...serverBadges } } });
      }
      if (url === "/v1/me/preferences/file_browser" && init?.method === "PATCH") {
        const val = JSON.parse(String(init.body)).value as Record<string, unknown>;
        serverFileBrowser = { ...serverFileBrowser, ...val };
        return Response.json({
          version: 1,
          settings: { file_browser: { ...serverFileBrowser } },
        });
      }
      return Response.json({
        user_id: "alice",
        preferences: {
          version: 1,
          settings: { host_badges: serverBadges, file_browser: serverFileBrowser },
        },
      });
    });

    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: { host_badges: serverBadges, file_browser: serverFileBrowser },
      },
      fetcher,
      "alice",
    );

    // Another device edits host-other concurrently before this device edits host-local.
    serverBadges = {
      ...serverBadges,
      "host-other": { pattern: "dashed", label: "OT" },
    };
    patchHostBadge("host-local", { pattern: "double", label: "LC" });
    addFavorite("host-local", "/opt/work/project");
    writeViewingMarkerMode("checked");
    await vi.advanceTimersByTimeAsync(251);

    const badgePatch = fetcher.mock.calls.find(([url]) => url === "/v1/me/preferences/host_badges");
    expect(JSON.parse(String(badgePatch?.[1]?.body)).value).toEqual({
      "host-local": { pattern: "double", label: "LC" },
    });
    expect(readHostBadgePreferences()).toEqual({
      "host-remote": { pattern: "dotted", label: "RM" },
      "host-other": { pattern: "dashed", label: "OT" },
      "host-local": { pattern: "double", label: "LC" },
    });

    const fbPatch = fetcher.mock.calls.find(([url]) => url === "/v1/me/preferences/file_browser");
    expect(JSON.parse(String(fbPatch?.[1]?.body)).value).toMatchObject({
      sendViewingMarker: "checked",
      favorites: [{ hostId: "host-local", path: "/opt/work/project" }],
    });
    expect(readFileBrowserPreferences()).toMatchObject({
      sendViewingMarker: "checked",
      favorites: [{ hostId: "host-local", path: "/opt/work/project" }],
      aliases: { "host:host-remote:/data/shared": "Remote Shared" },
    });
  });
});
