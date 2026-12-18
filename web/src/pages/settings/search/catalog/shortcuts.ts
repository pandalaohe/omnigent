// The Keyboard shortcuts page's own controls; its rows come from the shortcut registry.

import { settingsEntry, settingsEntryFamily, type SettingsAvailability } from "./types";
import { SHORTCUT_EDITOR_GROUPS } from "@/pages/settings/mergedShortcuts";
import { TERMINAL_BINDING_IDS, TERMINAL_BINDINGS } from "@/lib/terminalKeyboardPreferences";
import { interfaceText } from "@/lib/interfaceText";
import { currentShortcutPlatform } from "@/lib/keyboardShortcutPreferences";

export const SHORTCUT_CATEGORIES = [
  { id: "general", label: interfaceText("shortcutsGeneral") },
  { id: "chats", label: interfaceText("shortcutsInChats") },
  { id: "navigation", label: interfaceText("shortcutsNavigation") },
  { id: "view", label: interfaceText("shortcutsView") },
  { id: "menus", label: interfaceText("shortcutsMenusTerminal") },
  { id: "mobile", label: interfaceText("shortcutsMobileControls") },
] as const;

const categoryNames = SHORTCUT_CATEGORIES.map(({ label }) => label);
const categoriesLabel = interfaceText("shortcutsCategories");

export const SHORTCUT_CATEGORIES_ENTRY = settingsEntry({
  id: "shortcut-categories",
  section: "shortcuts",
  label: categoriesLabel,
  description: interfaceText("shortcutsCategoriesDescription"),
  parts: { category: categoriesLabel },
  partChoices: { category: categoryNames },
  choiceTemplates: {
    category: Object.fromEntries(
      categoryNames.map((label) => [label, { before: `${label} `, count: true }]),
    ),
  },
  focus: "category",
});

export const SHORTCUTS_SEARCH_ENTRY = settingsEntry({
  id: "shortcuts-search",
  section: "shortcuts",
  label: "Search shortcuts",
  description: "Filter the keyboard shortcuts by name, group or keys.",
  keywords: ["filter", "find", "keyboard", "hotkey", "chord"],
  parts: { search: "Search shortcuts" },
});

export const SHORTCUT_FILTER_ENTRY = settingsEntry({
  id: "shortcuts-changed-only",
  section: "shortcuts",
  label: "Changed only",
  description: "Show only shortcuts changed from their defaults.",
  parts: { toggle: "Changed only" },
});
export const MAC_KEY_POSITIONS_ENTRY = settingsEntry({
  id: "shortcuts-mac-key-positions",
  section: "shortcuts",
  label: "Use Windows key positions",
  available: () => currentShortcutPlatform() === "macos",
  description: "Use Windows key positions for default shortcuts on Mac.",
  parts: { toggle: "Use Windows key positions" },
});
export const SHORTCUT_GROUP_ENTRIES = SHORTCUT_EDITOR_GROUPS.map((group) =>
  settingsEntry({
    id: `shortcut-group.${group.id}`,
    section: "shortcuts",
    label: group.label,
    description: group.note ?? "Keyboard shortcuts in this group.",
    ...(group.id === "files"
      ? { available: (availability: SettingsAvailability) => availability.workspaceTabs }
      : {}),
    parts: { disclosure: group.note ? `${group.label}· ${group.note}` : group.label },
  }),
);
export const TERMINAL_SHORTCUTS_ENTRY = settingsEntry({
  id: "terminal-shortcuts",
  section: "shortcuts",
  label: "Terminal",
  description: "Hardware shortcuts while the terminal has focus.",
  parts: {
    disclosure: "Terminal",
    platform: "Client platform",
    mapping: "Hardware modifier mapping",
    ctrl: "Physical Ctrl",
    alt: "Physical Alt / Option",
    meta: "Physical Win / Cmd / Super",
    paste: "Paste box",
  },
  partChoices: {
    platform: ["macOS", "Windows", "Linux"],
    mapping: ["By name", "Alt as Cmd", "Swap Alt and Cmd", "Custom"],
    ctrl: ["Ctrl", "Alt / Option", "Command"],
    alt: ["Ctrl", "Alt / Option", "Command"],
    meta: ["Ctrl", "Alt / Option", "Command"],
    paste: ["Always", "When clipboard is blocked", "Never"],
  },
  presence: {
    ctrl: { states: ["custom"] },
    alt: { states: ["custom"] },
    meta: { states: ["custom"] },
  },
});
export const TERMINAL_BINDING_ENTRIES = TERMINAL_BINDING_IDS.map((id) => {
  const label = TERMINAL_BINDINGS[id].label;
  return settingsEntry({
    id: `terminal-binding.${id}`,
    section: "shortcuts",
    label,
    description: "Terminal hardware shortcut.",
    parts: {
      record: `Record macOS shortcut for ${label}`,
      restore: `Restore macOS shortcut for ${label}`,
    },
    nameAlternatives: {
      record: {
        windows: `Record Windows shortcut for ${label}`,
        linux: `Record Linux shortcut for ${label}`,
      },
      restore: {
        windows: `Restore Windows shortcut for ${label}`,
        linux: `Restore Linux shortcut for ${label}`,
      },
    },
  });
});
export const MOBILE_KEY_BAR_ENTRY = settingsEntry({
  id: "mobile-key-bar",
  section: "shortcuts",
  label: "Terminal key bar",
  description: "Edit the terminal key bar for each page.",
  parts: {
    surface: "Terminal key bar page",
    enabled: "Show key bar on this page",
    keyboard: "Only while the phone keyboard is up",
    restore: "Restore defaults",
    save: "Save as my preset",
    load: "Load my preset",
    copy: "Copy from Native terminal",
  },
  partChoices: { surface: ["Shell", "Native terminal"] },
  nameAlternatives: { copy: { shell: "Copy from Shell" } },
  presence: { load: { states: ["preset"] } },
});
export const MOBILE_KEY_ROW_FAMILY = settingsEntryFamily({
  key: "mobile-key-bar-row",
  members: ["top", "bottom"] as const,
  build: (row) => {
    const label = row === "top" ? "Top row" : "Bottom row";
    const lower = label.toLowerCase();
    const entry = {
      id: `mobile-key-bar.${row}`,
      section: "shortcuts",
      label,
      description: "Arrange the terminal key bar row.",
      regions: { keys: { rowActions: { edit: { dataName: true }, addPage: { dataName: true } } } },
      parts: {
        unpin: `Unpin one ${lower} key`,
        pin: `Pin one more ${lower} key`,
        add: "Add key",
        drag: `Drag to change how many ${lower} keys are pinned`,
      },
    } as const;
    return row === "bottom"
      ? settingsEntry({
          ...entry,
          parts: { ...entry.parts, enabled: "Show bottom terminal key row" },
        })
      : settingsEntry(entry);
  },
});
export const SHORTCUTS_SETTINGS = [
  SHORTCUTS_SEARCH_ENTRY,
  SHORTCUT_CATEGORIES_ENTRY,
  SHORTCUT_FILTER_ENTRY,
  MAC_KEY_POSITIONS_ENTRY,
  ...SHORTCUT_GROUP_ENTRIES,
  TERMINAL_SHORTCUTS_ENTRY,
  ...TERMINAL_BINDING_ENTRIES,
  MOBILE_KEY_BAR_ENTRY,
  ...MOBILE_KEY_ROW_FAMILY.entries,
] as const;
