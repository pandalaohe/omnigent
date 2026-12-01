// Unified shortcut groups and filtering for Settings → Keyboard shortcuts:
// merges editable fork bindings with upstream read-only registry rows into one
// list and delegates matching to upstream's filterShortcutPage and chordQuery.

import {
  DEFAULT_SHORTCUT_DEFINITIONS,
  SHORTCUT_ACTION_IDS,
  currentShortcutPlatform,
  eventMatchesShortcut,
  hasCustomShortcutBindings,
  isShortcutActionEnabled,
  readMacWindowsKeyPositions,
  resolveShortcutBindings,
  shortcutAriaKeys,
  shortcutBindingLabels,
  type KeyboardShortcutPreferences,
  type ShortcutActionId,
  type ShortcutDefaultContext,
  type ShortcutGroupId,
  type ShortcutPlatform,
} from "@/lib/keyboardShortcutPreferences";
import type { KeyChordInput } from "@/lib/shortcuts/chord";
import {
  shortcutBinding,
  type ShortcutEnvironment,
  type ShortcutGroupId as RegistryGroupId,
  type ShortcutId,
} from "@/lib/shortcuts/registry";
import type { ShortcutPageGroup, ShortcutPageRow } from "@/lib/shortcuts/shortcutPage";

import { parseChordQuery } from "./search/chordQuery";
import { shortcutSettingsEntryId } from "./search/shortcutEntries";
import { filterShortcutPage } from "./shortcutsFilter";

export interface ShortcutEditorGroupMeta {
  id: ShortcutGroupId;
  label: string;
  note?: string;
}

export const SHORTCUT_EDITOR_GROUPS: readonly ShortcutEditorGroupMeta[] = [
  { id: "general", label: "General" },
  { id: "chats", label: "In chats" },
  { id: "navigation", label: "Navigation" },
  { id: "view", label: "View" },
  { id: "slash", label: "Slash commands", note: "while the suggestions menu is open" },
  { id: "questionCard", label: "Question cards", note: "while a question card has focus" },
];

/** Common everyday groups open by default; specialized groups (Slash commands, Question cards, Terminal) start folded. */
export const DEFAULT_OPEN_SHORTCUT_GROUPS: ReadonlySet<string> = new Set([
  "general",
  "chats",
  "navigation",
  "view",
]);

export const SHORTCUT_PLATFORMS: readonly { id: ShortcutPlatform; label: string }[] = [
  { id: "macos", label: "macOS" },
  { id: "windows", label: "Windows" },
  { id: "linux", label: "Linux" },
];

/** Maps each editable action to the upstream registry row it supersedes, so no shortcut appears twice. */
export const ACTION_TO_SHORTCUT_ID: Readonly<Partial<Record<ShortcutActionId, ShortcutId>>> = {
  newSession: "session.new",
  commandPalette: "palette.commands",
  findSession: "palette.sessions",
  renameSession: "session.rename",
  openSettings: "settings.open",
  showShortcuts: "shortcuts.show",
  sendMessage: "composer.send",
  newLine: "composer.newLine",
  recallPreviousPrompt: "composer.previousPrompt",
  recallNextPrompt: "composer.nextPrompt",
  approvePrompt: "approval.accept",
  openModelPicker: "model.picker",
  cycleModel: "model.cycle",
  cycleEffort: "effort.cycle",
  cyclePermissionMode: "composer.cyclePermissionMode",
  focusComposer: "composer.focus",
  voiceDictation: "dictation.toggle",
  stopResponse: "response.stop",
  recentSessions: "sessions.recent",
  archiveSession: "session.archive",
  pinnedSession: "session.number",
  toggleViewMode: "view.mode",
  toggleConversationsSidebar: "sidebar.left",
  toggleWorkspaceSidebar: "sidebar.right",
  searchWorkspaceContents: "workspace.searchContents",
  newBrowserTab: "browser.newTab",
  newShell: "terminal.new",
  previousPane: "pane.previous",
  nextPane: "pane.next",
  splitTerminalColumns: "terminal.splitRight",
  splitTerminalRows: "terminal.splitDown",
  previousSuggestion: "slash.previous",
  applySuggestion: "slash.apply",
  dismissSuggestions: "slash.dismiss",
  questionCardNextOrSubmit: "question.next",
  questionCardCancel: "question.cancel",
};

const SHORTCUT_ID_TO_ACTION = new Map<ShortcutId, ShortcutActionId>(
  Object.entries(ACTION_TO_SHORTCUT_ID).map(([actionId, shortcutId]) => [
    shortcutId,
    actionId as ShortcutActionId,
  ]),
);

/** Editable actions whose default binding or row split differs from upstream's registry chord. */
const DIVERGENT_DEFAULT_ACTIONS: ReadonlySet<ShortcutActionId> = new Set([
  "archiveSession",
  "newBrowserTab",
  "previousSuggestion",
  "questionCardNextOrSubmit",
  "questionCardCancel",
]);

/** Maps upstream registry group ids (locale-independent) to editor group ids when merging read-only rows. */
const REGISTRY_GROUP_TO_EDITOR_GROUP: Readonly<Partial<Record<RegistryGroupId, ShortcutGroupId>>> =
  {
    general: "general",
    chats: "chats",
    navigation: "navigation",
    view: "view",
    panes: "view",
    slash: "slash",
  };

/** Upstream read-only shortcuts that belong under Question cards alongside our editable card controls. */
const QUESTION_CARD_READONLY_IDS: ReadonlySet<ShortcutId> = new Set(["question.pickOption"]);

export type MergedShortcutItem =
  | {
      kind: "editable";
      key: string;
      actionId: ShortcutActionId;
      shortcutId?: ShortcutId;
      anchorRow?: ShortcutPageRow;
    }
  | {
      kind: "readonly";
      key: string;
      row: ShortcutPageRow;
    };

export interface MergedShortcutGroup {
  id: string;
  label: string;
  note?: string;
  items: MergedShortcutItem[];
}

export function isShortcutActionChanged(
  preferences: KeyboardShortcutPreferences,
  actionId: ShortcutActionId,
): boolean {
  const preference = preferences.actions[actionId];
  return (
    preference?.enabled === false ||
    preference?.common !== undefined ||
    Object.keys(preference?.platformOverrides ?? {}).length > 0
  );
}

/**
 * Builds one deduplicated list of groups combining our editable actions and any upstream
 * read-only registry rows from `pageGroups`. Preserves upstream's row ordering where mapped
 * rows appear, attaches Settings search anchors (`shortcut.<id>`) to every mapped row, and
 * keeps future upstream-only groups automatically visible.
 */
export function buildMergedShortcutGroups(
  pageGroups: readonly ShortcutPageGroup[],
): MergedShortcutGroup[] {
  const upstreamById = new Map<ShortcutId, ShortcutPageRow>();
  for (const group of pageGroups) {
    for (const row of group.items) {
      upstreamById.set(row.shortcutId, row);
    }
  }

  const itemsByGroup = new Map<string, MergedShortcutItem[]>(
    SHORTCUT_EDITOR_GROUPS.map((group) => [group.id, []]),
  );
  const placedActions = new Set<ShortcutActionId>();
  const extraGroups: MergedShortcutGroup[] = [];
  const extraGroupMap = new Map<string, MergedShortcutGroup>();

  const makeEditableItem = (actionId: ShortcutActionId): MergedShortcutItem => {
    const shortcutId = ACTION_TO_SHORTCUT_ID[actionId];
    const upstreamRow = shortcutId ? upstreamById.get(shortcutId) : undefined;
    const definition = DEFAULT_SHORTCUT_DEFINITIONS[actionId];
    return {
      kind: "editable",
      key: `action:${actionId}`,
      actionId,
      shortcutId,
      anchorRow:
        shortcutId !== undefined
          ? (upstreamRow ?? { label: definition.label, keys: [], shortcutId })
          : undefined,
    };
  };

  for (const upstreamGroup of pageGroups) {
    for (const row of upstreamGroup.items) {
      const mappedAction = SHORTCUT_ID_TO_ACTION.get(row.shortcutId);
      if (mappedAction !== undefined) {
        const targetGroupId = DEFAULT_SHORTCUT_DEFINITIONS[mappedAction].group;
        if (!placedActions.has(mappedAction)) {
          placedActions.add(mappedAction);
          itemsByGroup.get(targetGroupId)?.push(makeEditableItem(mappedAction));
        }
        continue;
      }

      const readonlyItem: MergedShortcutItem = {
        kind: "readonly",
        key: `readonly:${row.shortcutId}`,
        row,
      };
      const registryGroup = shortcutBinding(row.shortcutId)?.group;
      const targetGroupId = QUESTION_CARD_READONLY_IDS.has(row.shortcutId)
        ? "questionCard"
        : registryGroup !== undefined
          ? REGISTRY_GROUP_TO_EDITOR_GROUP[registryGroup]
          : undefined;
      if (targetGroupId !== undefined) {
        itemsByGroup.get(targetGroupId)?.push(readonlyItem);
      } else {
        const extraId = `upstream:${registryGroup ?? upstreamGroup.title}`;
        let extra = extraGroupMap.get(extraId);
        if (!extra) {
          extra = {
            id: extraId,
            label: upstreamGroup.title,
            ...(upstreamGroup.note ? { note: upstreamGroup.note } : {}),
            items: [],
          };
          extraGroupMap.set(extraId, extra);
          extraGroups.push(extra);
        }
        extra.items.push(readonlyItem);
      }
    }
  }

  for (const actionId of SHORTCUT_ACTION_IDS) {
    if (placedActions.has(actionId)) continue;
    placedActions.add(actionId);
    const definition = DEFAULT_SHORTCUT_DEFINITIONS[actionId];
    const bucket = itemsByGroup.get(definition.group);
    if (!bucket) continue;
    // Place "Go to file" right after "Open command palette" in General.
    if (actionId === "findFile") {
      const paletteIndex = bucket.findIndex(
        (item) => item.kind === "editable" && item.actionId === "commandPalette",
      );
      if (paletteIndex !== -1) {
        bucket.splice(paletteIndex + 1, 0, makeEditableItem(actionId));
        continue;
      }
    }
    bucket.push(makeEditableItem(actionId));
  }

  const baseGroups: MergedShortcutGroup[] = SHORTCUT_EDITOR_GROUPS.flatMap((group) => {
    const items = itemsByGroup.get(group.id) ?? [];
    if (items.length === 0) return [];
    return [
      {
        id: group.id,
        label: group.label,
        ...(group.note ? { note: group.note } : {}),
        items,
      },
    ];
  });

  return [...baseGroups, ...extraGroups];
}

/** Finds the group id owning a Settings search anchor id (such as `shortcut.palette.commands`). */
export function findGroupIdForSettingsItem(
  groups: readonly MergedShortcutGroup[],
  itemId: string,
): string | null {
  for (const group of groups) {
    for (const item of group.items) {
      const shortcutId = item.kind === "editable" ? item.shortcutId : item.row.shortcutId;
      if (shortcutId !== undefined && shortcutSettingsEntryId({ shortcutId }) === itemId) {
        return group.id;
      }
    }
  }
  return null;
}

const queryWords = (text: string) => text.toLocaleLowerCase().split(/\s+/).filter(Boolean);

function toEditableKeyboardEvent(chord: KeyChordInput): KeyboardEvent {
  return {
    key: chord.key,
    code: chord.code ?? "",
    metaKey: chord.metaKey,
    ctrlKey: chord.ctrlKey,
    altKey: chord.altKey,
    shiftKey: chord.shiftKey,
  } as KeyboardEvent;
}

function editableRowMatchesExtra(
  actionId: ShortcutActionId,
  group: MergedShortcutGroup,
  parts: readonly string[],
  defaultContext: ShortcutDefaultContext,
  query: string,
): boolean {
  const definition = DEFAULT_SHORTCUT_DEFINITIONS[actionId];
  const enabled = isShortcutActionEnabled(actionId);

  // Match any platform's effective binding when a typed chord is queried (e.g. a custom or
  // platform-specific binding, or a digit chord against a Digit* pinned-session binding).
  if (enabled) {
    for (const { id: platform } of SHORTCUT_PLATFORMS) {
      const parsed = parseChordQuery(query, platform === "macos");
      if (!parsed) continue;
      const event = toEditableKeyboardEvent(parsed);
      const bindings = resolveShortcutBindings(actionId, platform, defaultContext);
      if (bindings.some((binding) => eventMatchesShortcut(event, binding, platform))) {
        return true;
      }
    }
  }

  // Match multi-word queries across label, note, group title/note, and effective keys on any platform.
  const haystack = [
    definition.label,
    definition.note ?? "",
    group.label,
    group.note ?? "",
    ...SHORTCUT_PLATFORMS.flatMap(({ id: platform }) =>
      resolveShortcutBindings(actionId, platform, defaultContext).flatMap((binding) => [
        shortcutBindingLabels(binding, platform).join(" "),
        shortcutAriaKeys(binding, platform),
      ]),
    ),
  ]
    .join(" ")
    .toLocaleLowerCase();
  return parts.every((part) => haystack.includes(part));
}

export interface FilterMergedShortcutsOptions {
  query: string;
  changedOnly: boolean;
  environment: ShortcutEnvironment;
  defaultContext: ShortcutDefaultContext;
  preferences: KeyboardShortcutPreferences;
  platform?: ShortcutPlatform;
}

/**
 * Filters the merged shortcut groups using upstream's `filterShortcutPage` for name, group,
 * displayed-key and registry-chord matching, plus fork-specific support for custom bindings,
 * cross-platform overrides, row notes, and the `Changed only` switch.
 */
export function filterMergedShortcutGroups(
  groups: readonly MergedShortcutGroup[],
  options: FilterMergedShortcutsOptions,
): MergedShortcutGroup[] {
  const { query, changedOnly, environment, defaultContext, preferences } = options;
  const platform = options.platform ?? currentShortcutPlatform();
  const useMacWinPositions = platform === "macos" && readMacWindowsKeyPositions();

  const candidateGroups = groups
    .map((group) => ({
      ...group,
      items: changedOnly
        ? group.items.filter(
            (item) =>
              item.kind === "editable" && isShortcutActionChanged(preferences, item.actionId),
          )
        : group.items,
    }))
    .filter((group) => group.items.length > 0);

  const parts = queryWords(query);
  if (parts.length === 0) return candidateGroups;

  // Map every candidate item to a ShortcutPageRow so upstream's filterShortcutPage runs directly.
  const syntheticRowToKey = new WeakMap<ShortcutPageRow, string>();
  const pageGroups: ShortcutPageGroup[] = candidateGroups.map((group) => ({
    title: group.label,
    ...(group.note ? { note: group.note } : {}),
    items: group.items.map((item) => {
      if (item.kind === "readonly") {
        const clone: ShortcutPageRow = { ...item.row };
        syntheticRowToKey.set(clone, item.key);
        return clone;
      }
      const definition = DEFAULT_SHORTCUT_DEFINITIONS[item.actionId];
      const enabled = isShortcutActionEnabled(item.actionId);
      const effective = enabled
        ? resolveShortcutBindings(item.actionId, platform, defaultContext)
        : [];
      const keys = effective[0] ? shortcutBindingLabels(effective[0], platform) : [];
      const alternateKeys = effective[1]
        ? shortcutBindingLabels(effective[1], platform)
        : undefined;
      const canUseRegistryChord =
        item.shortcutId !== undefined &&
        enabled &&
        !hasCustomShortcutBindings(item.actionId) &&
        !useMacWinPositions &&
        !DIVERGENT_DEFAULT_ACTIONS.has(item.actionId) &&
        !(item.actionId === "newSession" && defaultContext.nativeShell);
      const row = {
        label: definition.label,
        keys,
        ...(alternateKeys ? { alternateKeys } : {}),
        shortcutId: (canUseRegistryChord ? item.shortcutId : undefined) as ShortcutId,
      };
      syntheticRowToKey.set(row, item.key);
      return row;
    }),
  }));

  const upstreamMatchedKeys = new Set<string>();
  for (const matchedGroup of filterShortcutPage(pageGroups, query, environment)) {
    for (const matchedRow of matchedGroup.items) {
      const key = syntheticRowToKey.get(matchedRow);
      if (key) upstreamMatchedKeys.add(key);
    }
  }

  return candidateGroups.flatMap((group) => {
    const items = group.items.filter((item) => {
      if (upstreamMatchedKeys.has(item.key)) return true;
      if (item.kind === "editable") {
        return editableRowMatchesExtra(item.actionId, group, parts, defaultContext, query);
      }
      return false;
    });
    return items.length > 0 ? [{ ...group, items }] : [];
  });
}
