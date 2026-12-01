import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  readKeyboardShortcutPreferences,
  writeShortcutPreference,
} from "@/lib/keyboardShortcutPreferences";
import type { ShortcutEnvironment } from "@/lib/shortcuts/registry";
import { type ShortcutPageContext, shortcutPageGroups } from "@/lib/shortcuts/shortcutPage";

import {
  buildMergedShortcutGroups,
  filterMergedShortcutGroups,
  findGroupIdForSettingsItem,
} from "./mergedShortcuts";

const MAC_ENV: ShortcutEnvironment = {
  mac: true,
  native: false,
  desktopMenu: false,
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
});
