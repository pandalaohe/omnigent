// Keyboard shortcut rows as search entries, generated from the rows the Keyboard shortcuts
// page lists, so the two can't disagree. An entry keeps the binding id, not key strings: the
// keys come from the live page row wherever an entry is shown.

import {
  DEFAULT_SHORTCUT_DEFINITIONS,
  type ShortcutActionId,
} from "@/lib/keyboardShortcutPreferences";
import {
  ACTION_TO_SHORTCUT_ID,
  registryPreferenceAction,
} from "@/lib/shortcuts/registryPreferences";

import type { ShortcutPageGroup, ShortcutPageRow } from "@/lib/shortcuts/shortcutPage";

import type { SettingsEntry } from "./catalog/types";

const SHORTCUT_KEYWORDS = ["shortcut", "keyboard", "hotkey", "keys"] as const;

// One object per binding and heading, so rows and effects that depend on an entry stay stable.
const entryCache = new Map<string, SettingsEntry>();

export function shortcutSettingsEntryId(row: Pick<ShortcutPageRow, "shortcutId">): string {
  return `shortcut.${row.shortcutId}`;
}

/** The entry for one page row, listed under `group`'s heading. */
export function shortcutSettingsEntry(
  row: ShortcutPageRow,
  group: Pick<ShortcutPageGroup, "title">,
): SettingsEntry {
  const id = shortcutSettingsEntryId(row);
  const cacheKey = `${id}\u0000${row.label}\u0000${group.title}\u0000${row.editable ?? ""}`;
  const cached = entryCache.get(cacheKey);
  if (cached) return cached;
  const action = row.editable === false ? undefined : registryPreferenceAction(row.shortcutId);
  const entry: SettingsEntry = {
    id,
    section: "shortcuts",
    label: row.label,
    description: group.title,
    keywords: SHORTCUT_KEYWORDS,
    shortcutId: row.shortcutId,
    ...(action ? editableShortcutParts(action) : {}),
  };
  entryCache.set(cacheKey, entry);
  return entry;
}

/** Every row the page lists for these groups, in page order. */
export function shortcutSettingsEntries(groups: readonly ShortcutPageGroup[]): SettingsEntry[] {
  return groups.flatMap((group) => group.items.map((row) => shortcutSettingsEntry(row, group)));
}

/** Controls on an editable shortcut row, including its optional platform overrides. */
function editableShortcutParts(
  action: ShortcutActionId,
): Pick<SettingsEntry, "parts" | "presence" | "nameAlternatives" | "regions" | "overlays"> {
  const label = DEFAULT_SHORTCUT_DEFINITIONS[action].label;
  const parts: Record<string, string> = {
    enabled: `Disable ${label} shortcut`,
    record: `Record common shortcut for ${label}`,
    restore: `Restore default shortcut for ${label}`,
    add: `Add system override for ${label}`,
  };
  const presence: NonNullable<SettingsEntry["presence"]> = {};
  for (const [id, platform] of [
    ["macos", "macOS"],
    ["windows", "Windows"],
    ["linux", "Linux"],
  ]) {
    for (const [prefix, name] of [
      ["record", `Record ${platform} shortcut for ${label}`],
      ["restore", `Restore ${platform} shortcut for ${label}`],
      ["delete", `Delete ${platform} override for ${label}`],
    ]) {
      parts[`${prefix}-${id}`] = name;
      (presence as Record<string, { states: string[] }>)[`${prefix}-${id}`] = {
        states: [`${id} override`],
      };
    }
  }
  const polling = action === "pollSessions";
  return {
    parts: polling
      ? {
          ...parts,
          pollingWindow: "Polling window",
          backgroundPolling: "Deprioritize background and Goal sessions while polling",
        }
      : parts,
    presence,
    nameAlternatives: { enabled: { disabled: `Enable ${label} shortcut` } },
    overlays: { add: {} },
    regions: { platforms: { rowActions: { macos: "macOS", windows: "Windows", linux: "Linux" } } },
  };
}

/** Fork-only actions have no registry binding, but still own their editor controls. */
export function editableShortcutSettingsEntry(
  action: ShortcutActionId,
  group: string,
): SettingsEntry {
  const shortcutId = ACTION_TO_SHORTCUT_ID[action];
  if (shortcutId)
    return shortcutSettingsEntry(
      { shortcutId, label: DEFAULT_SHORTCUT_DEFINITIONS[action].label, keys: [] },
      { title: group },
    );
  const id = `shortcut-action.${action}`;
  const cacheKey = `${id}\u0000${group}`;
  const cached = entryCache.get(cacheKey);
  if (cached) return cached;
  const entry: SettingsEntry = {
    id,
    section: "shortcuts",
    label: DEFAULT_SHORTCUT_DEFINITIONS[action].label,
    description: group,
    keywords: SHORTCUT_KEYWORDS,
    ...editableShortcutParts(action),
  };
  entryCache.set(cacheKey, entry);
  return entry;
}
