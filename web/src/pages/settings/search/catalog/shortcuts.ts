// The Keyboard shortcuts page's own controls; its rows come from the shortcut registry.

import { settingsEntry } from "./types";
import { interfaceText } from "@/lib/interfaceText";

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

export const SHORTCUTS_SETTINGS = [SHORTCUTS_SEARCH_ENTRY, SHORTCUT_CATEGORIES_ENTRY] as const;
