import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  readKeyboardShortcutPreferences,
  writeShortcutPreference,
} from "@/lib/keyboardShortcutPreferences";
import type { ShortcutEnvironment } from "@/lib/shortcuts/registry";
import { type ShortcutPageContext, shortcutPageGroups } from "@/lib/shortcuts/shortcutPage";

import {
  buildMergedShortcutGroups,
  effectiveShortcutPageGroups,
  effectiveShortcutPageRow,
  filterMergedShortcutGroups,
  findGroupIdForSettingsItem,
  mergedChordMatcher,
} from "./mergedShortcuts";
import { BARE_KEY_TIER, CHORD_TIER } from "./search/chordQuery";
import type { SettingsAvailability } from "./search/catalog/types";
import { searchSettings, settingsSearchTargets, textMatcher } from "./search/settingsSearchIndex";
import { shortcutSettingsEntries } from "./search/shortcutEntries";

const SHOWN_AVAILABILITY: SettingsAvailability = {
  globalShortcut: true,
  floatingComposerShortcut: true,
  widenWindowForRightSidebar: true,
  inAppBrowser: true,
  desktopAppHandoff: true,
  adminView: true,
  accountsEnabled: true,
  customAgentControls: true,
  archiveWorktreeCleanup: true,
  mcpServices: true,
  integrationProviders: { github: true, databricks: true },
  projectKanban: true,
  sessionTitleInstructions: true,
  floatingPanes: true,
  proactiveAgent: true,
  taskBoardAttention: true,
  workspaceTabs: true,
  blindCredentials: true,
  taskBoardTestNotices: true,
};

const MAC_ENV: ShortcutEnvironment = {
  mac: true,
  native: false,
  desktopMenu: false,
  goMenu: false,
  submitWithModEnter: false,
};

const WIN_ENV: ShortcutEnvironment = { ...MAC_ENV, mac: false };

const CONTEXT: ShortcutPageContext = {
  native: false,
  electron: false,
  browser: true,
  submitWithModEnter: false,
  preventsKeyboardSubmit: false,
  contentSearch: true,
  grids: true,
  splitTerminal: true,
  siblingSessions: true,
  desktopCommands: false,
  quickPick: false,
  alwaysSteer: false,
};

describe("mergedShortcuts", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    localStorage.clear();
  });

  it("merges upstream read-only rows without duplicating editable shortcuts", () => {
    const pageGroups = shortcutPageGroups(CONTEXT, true);
    const merged = buildMergedShortcutGroups(pageGroups);

    expect(merged.map((group) => group.id)).toEqual([
      "general",
      "chats",
      "navigation",
      "view",
      "slash",
      "questionCard",
    ]);

    const general = merged.find((group) => group.id === "general")!;
    const paletteRows = general.items.filter(
      (item) =>
        (item.kind === "editable" && item.actionId === "commandPalette") ||
        (item.kind === "readonly" && item.row.shortcutId === "palette.commands"),
    );
    expect(paletteRows).toHaveLength(1);
    expect(paletteRows[0].kind).toBe("editable");

    // Read-only upstream rows that have no editable action remain in General.
    expect(
      general.items.some(
        (item) => item.kind === "readonly" && item.row.shortcutId === "session.toggleUnread",
      ),
    ).toBe(true);
    expect(
      general.items.some(
        (item) => item.kind === "readonly" && item.row.shortcutId === "session.addSibling",
      ),
    ).toBe(true);

    // Every upstream registry row in pageGroups has a Settings search anchor in the merged list.
    for (const group of pageGroups) {
      for (const row of group.items) {
        expect(findGroupIdForSettingsItem(merged, `shortcut.${row.shortcutId}`)).not.toBeNull();
      }
    }
  });

  it("maps read-only rows by locale-independent registry group id even when titles are localized", () => {
    const localized = shortcutPageGroups(CONTEXT, true).map((group) => ({
      ...group,
      title: `ZH:${group.title}`,
    }));
    const merged = buildMergedShortcutGroups(localized);
    expect(merged.map((group) => group.id)).toEqual([
      "general",
      "chats",
      "navigation",
      "view",
      "slash",
      "questionCard",
    ]);
    const general = merged.find((group) => group.id === "general")!;
    expect(
      general.items.some(
        (item) => item.kind === "readonly" && item.row.shortcutId === "session.toggleUnread",
      ),
    ).toBe(true);
  });

  it("filters by name, group, typed chord, and digit ranges via upstream filterShortcutPage", () => {
    const macGroups = buildMergedShortcutGroups(shortcutPageGroups(CONTEXT, true));
    const winGroups = buildMergedShortcutGroups(shortcutPageGroups(CONTEXT, false));
    const labelsFor = (
      groups: typeof macGroups,
      query: string,
      environment: ShortcutEnvironment,
      platform: "macos" | "windows",
    ) =>
      filterMergedShortcutGroups(groups, {
        query,
        changedOnly: false,
        environment,
        defaultContext: { submitWithModEnter: false, nativeShell: false },
        preferences: readKeyboardShortcutPreferences(),
        platform,
      }).flatMap((group) =>
        group.items.map((item) => (item.kind === "readonly" ? item.row.label : item.actionId)),
      );

    expect(labelsFor(macGroups, "Cycle MODEL", MAC_ENV, "macos")).toEqual(["cycleModel"]);
    expect(labelsFor(macGroups, "⌘K", MAC_ENV, "macos")).toEqual(["commandPalette"]);
    expect(labelsFor(macGroups, "cmd+option+a", MAC_ENV, "macos")).toEqual(["Add nested agent"]);
    expect(labelsFor(macGroups, "ctrl+1", MAC_ENV, "macos")).toEqual(["Select a workspace tab"]);
    expect(labelsFor(macGroups, "cmd+option+3", MAC_ENV, "macos")).toEqual(["pinnedSession"]);
    expect(labelsFor(winGroups, "ctrl+k", WIN_ENV, "windows")).toEqual(["commandPalette"]);
    expect(labelsFor(winGroups, "alt+1", WIN_ENV, "windows")).toEqual(["Select a workspace tab"]);
    // Split slash rows match their own arrow keys rather than sharing slash.previous's partOf chord.
    const downMatches = labelsFor(macGroups, "down", MAC_ENV, "macos");
    expect(downMatches).toContain("nextSuggestion");
    expect(downMatches).not.toContain("previousSuggestion");

    const navGroups = filterMergedShortcutGroups(macGroups, {
      query: "navigation",
      changedOnly: false,
      environment: MAC_ENV,
      defaultContext: { submitWithModEnter: false, nativeShell: false },
      preferences: readKeyboardShortcutPreferences(),
      platform: "macos",
    });
    expect(navGroups.map((group) => group.id)).toEqual(["navigation"]);
  });

  it("matches rebound chords and stops matching stale default chords", () => {
    writeShortcutPreference("commandPalette", {
      common: [{ code: "F11", modifiers: [] }],
    });
    const macGroups = buildMergedShortcutGroups(shortcutPageGroups(CONTEXT, true));
    const filter = (query: string) =>
      filterMergedShortcutGroups(macGroups, {
        query,
        changedOnly: false,
        environment: MAC_ENV,
        defaultContext: { submitWithModEnter: false, nativeShell: false },
        preferences: readKeyboardShortcutPreferences(),
        platform: "macos",
      }).flatMap((group) => group.items.map((item) => item.key));

    expect(filter("F11")).toEqual(["action:commandPalette"]);
    expect(filter("⌘K")).toEqual([]);
  });

  it("hides read-only rows when Changed only is enabled", () => {
    writeShortcutPreference("commandPalette", {
      common: [{ code: "F11", modifiers: [] }],
    });
    const macGroups = buildMergedShortcutGroups(shortcutPageGroups(CONTEXT, true));
    const filtered = filterMergedShortcutGroups(macGroups, {
      query: "",
      changedOnly: true,
      environment: MAC_ENV,
      defaultContext: { submitWithModEnter: false, nativeShell: false },
      preferences: readKeyboardShortcutPreferences(),
      platform: "macos",
    });
    expect(filtered.flatMap((group) => group.items.map((item) => item.key))).toEqual([
      "action:commandPalette",
    ]);
  });

  it("preserves upstream group aliases, row aliases, and desktop menu accelerators", () => {
    const desktopEnv: ShortcutEnvironment = {
      mac: true,
      native: true,
      desktopMenu: true,
      goMenu: false,
      submitWithModEnter: false,
    };
    const desktopContext: ShortcutPageContext = {
      ...CONTEXT,
      native: true,
      electron: true,
      desktopCommands: true,
    };
    const groups = buildMergedShortcutGroups(shortcutPageGroups(desktopContext, true));
    const keysFor = (query: string) =>
      filterMergedShortcutGroups(groups, {
        query,
        changedOnly: false,
        environment: desktopEnv,
        defaultContext: { submitWithModEnter: false, nativeShell: true },
        preferences: readKeyboardShortcutPreferences(),
        platform: "macos",
      }).flatMap((group) => group.items.map((item) => item.key));

    expect(keysFor("cmd+t")).toContain("action:newBrowserTab");
    expect(keysFor("cmd+shift+a")).toContain("action:archiveSession");
    expect(keysFor("panes")).toEqual(
      expect.arrayContaining([
        "action:previousPane",
        "action:nextPane",
        "action:splitTerminalColumns",
        "action:splitTerminalRows",
      ]),
    );
    expect(keysFor("Focus previous pane")).toContain("action:previousPane");
    expect(keysFor("Navigate suggestions")).toContain("action:previousSuggestion");
  });

  it("orders Slash commands and Question cards in logical sequence", () => {
    const merged = buildMergedShortcutGroups(shortcutPageGroups(CONTEXT, true));
    const slashKeys = merged.find((group) => group.id === "slash")!.items.map((item) => item.key);
    expect(slashKeys).toEqual([
      "action:previousSuggestion",
      "action:nextSuggestion",
      "action:applySuggestion",
      "action:dismissSuggestions",
    ]);

    const questionKeys = merged
      .find((group) => group.id === "questionCard")!
      .items.map((item) => item.key);
    expect(questionKeys.slice(0, 6)).toEqual([
      "action:focusQuestionCard",
      "action:questionCardPreviousOption",
      "action:questionCardNextOption",
      "action:questionCardSelectOption",
      "readonly:question.pickOption",
      "action:questionCardNextOrSubmit",
    ]);
  });

  it("updates global Settings search previews and #14979 chord ranking for edited bindings", () => {
    const pageGroups = shortcutPageGroups(CONTEXT, true);
    const listedRows = new Set(
      pageGroups.flatMap((group) => group.items.map((row) => row.shortcutId)),
    );
    const targets = settingsSearchTargets(
      shortcutSettingsEntries(pageGroups),
      [{ id: "shortcuts", label: "Keyboard shortcuts" }],
      SHOWN_AVAILABILITY,
    );

    writeShortcutPreference("commandPalette", {
      common: [{ code: "KeyJ", modifiers: ["primary"] }],
    });
    const defaultContext = { submitWithModEnter: false, nativeShell: false };
    const paletteRow = pageGroups
      .flatMap((group) => group.items)
      .find((row) => row.shortcutId === "palette.commands")!;
    expect(
      effectiveShortcutPageRow(paletteRow, {
        environment: MAC_ENV,
        defaultContext,
        platform: "macos",
      }).keys,
    ).toEqual(["⌘", "J"]);

    const matcher = mergedChordMatcher(MAC_ENV, listedRows, defaultContext, "macos");
    const cmdJResults = searchSettings("cmd+j", targets, [matcher, textMatcher]);
    expect(cmdJResults[0]?.target.entry.shortcutId).toBe("palette.commands");
    expect(matcher("cmd+j")?.(cmdJResults[0]!.target)).toEqual({ tier: CHORD_TIER });
    expect(searchSettings("cmd+k", targets, [matcher])).toEqual([]);

    const tabMatch = matcher("tab");
    const applyTarget = targets.find((target) => target.entry.shortcutId === "slash.apply")!;
    expect(tabMatch?.(applyTarget)).toEqual({ tier: BARE_KEY_TIER });

    // Split Next suggestion (slash.next) is projected into global Settings search and matches Down Arrow.
    const mergedGroups = effectiveShortcutPageGroups(pageGroups, {
      environment: MAC_ENV,
      defaultContext,
      platform: "macos",
    });
    const mergedListed = new Set(
      mergedGroups.flatMap((group) => group.items.map((row) => row.shortcutId)),
    );
    const mergedTargets = settingsSearchTargets(
      shortcutSettingsEntries(mergedGroups),
      [{ id: "shortcuts", label: "Keyboard shortcuts" }],
      SHOWN_AVAILABILITY,
    );
    const mergedMatcher = mergedChordMatcher(MAC_ENV, mergedListed, defaultContext, "macos");
    const nextTarget = mergedTargets.find((target) => target.entry.shortcutId === "slash.next")!;
    expect(nextTarget).toBeDefined();
    expect(mergedMatcher("down")?.(nextTarget)).toEqual({ tier: BARE_KEY_TIER });
  });
});
