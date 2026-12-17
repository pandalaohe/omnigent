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
import { chordMatches, type KeyChordInput } from "@/lib/shortcuts/chord";
import {
  menuShortcutChords,
  shortcutBinding,
  type ShortcutEnvironment,
  type ShortcutGroupId as RegistryGroupId,
  type ShortcutId,
} from "@/lib/shortcuts/registry";
import type { ShortcutPageGroup, ShortcutPageRow } from "@/lib/shortcuts/shortcutPage";

import { BARE_KEY_TIER, CHORD_TIER, parseChordQuery, rowsForChord } from "./search/chordQuery";
import type { SettingsSearchMatcher } from "./search/settingsSearchIndex";
import {
  filterShortcutPage,
  type FilterableShortcutGroup,
  type FilterableShortcutRow,
} from "./shortcutsFilter";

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
  nextSuggestion: "slash.next",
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
  "nextSuggestion",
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

export type EditableKeyEvent = Pick<
  KeyboardEvent,
  "code" | "key" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey"
>;

export function toEditableKeyEvent(chord: KeyChordInput): EditableKeyEvent {
  return {
    key: chord.key,
    code: chord.code ?? "",
    metaKey: chord.metaKey,
    ctrlKey: chord.ctrlKey,
    altKey: chord.altKey,
    shiftKey: chord.shiftKey,
  };
}

export type MergedShortcutItem =
  | {
      kind: "editable";
      key: string;
      actionId: ShortcutActionId;
      shortcutId?: ShortcutId;
      anchorRow?: ShortcutPageRow;
      upstreamGroupTitle?: string;
      upstreamGroupNote?: string;
    }
  | {
      kind: "readonly";
      key: string;
      row: ShortcutPageRow;
      upstreamGroupTitle?: string;
      upstreamGroupNote?: string;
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

/** Whether an editable action's live binding diverges from the upstream registry chord. */
function actionOverridesRegistryChord(
  actionId: ShortcutActionId,
  platform: ShortcutPlatform,
  defaultContext: ShortcutDefaultContext,
): boolean {
  const useMacWinPositions = platform === "macos" && readMacWindowsKeyPositions();
  return (
    !isShortcutActionEnabled(actionId) ||
    hasCustomShortcutBindings(actionId) ||
    useMacWinPositions ||
    DIVERGENT_DEFAULT_ACTIONS.has(actionId) ||
    (actionId === "newSession" && defaultContext.nativeShell === true)
  );
}

function platformForEnvironment(
  environment: Pick<ShortcutEnvironment, "mac">,
  platform?: ShortcutPlatform,
): ShortcutPlatform {
  if (platform) return platform;
  if (environment.mac) return "macos";
  const detected = currentShortcutPlatform();
  return detected === "macos" ? "windows" : detected;
}

/**
 * Returns the live preview row for global Settings search: reflects custom bindings, disabled
 * state, and Windows-key-positions while keeping unmodified upstream range labels intact.
 */
export function effectiveShortcutPageRow(
  row: ShortcutPageRow,
  options: {
    environment: Pick<ShortcutEnvironment, "mac">;
    defaultContext: ShortcutDefaultContext;
    platform?: ShortcutPlatform;
  },
): ShortcutPageRow {
  const actionId = SHORTCUT_ID_TO_ACTION.get(row.shortcutId);
  if (!actionId) return row;
  const platform = platformForEnvironment(options.environment, options.platform);
  if (!actionOverridesRegistryChord(actionId, platform, options.defaultContext)) {
    return row;
  }
  const definition = DEFAULT_SHORTCUT_DEFINITIONS[actionId];
  const label =
    actionId === "previousSuggestion" || actionId === "nextSuggestion"
      ? definition.label
      : row.label;
  if (!isShortcutActionEnabled(actionId)) {
    return { ...row, label, keys: [], alternateKeys: undefined };
  }
  const effective = resolveShortcutBindings(actionId, platform, options.defaultContext);
  const keys = effective[0] ? shortcutBindingLabels(effective[0], platform) : [];
  const alternateKeys = effective[1] ? shortcutBindingLabels(effective[1], platform) : undefined;
  return {
    ...row,
    label,
    keys,
    alternateKeys,
  };
}

/**
 * Projects the merged Keyboard shortcuts groups into `ShortcutPageGroup[]` for global Settings
 * search, so every anchored row (including split `slash.next` / Next suggestion) uses its live
 * merged label, group, and key caps.
 */
export function effectiveShortcutPageGroups(
  pageGroups: readonly ShortcutPageGroup[],
  options: {
    environment: Pick<ShortcutEnvironment, "mac">;
    defaultContext: ShortcutDefaultContext;
    platform?: ShortcutPlatform;
  },
): ShortcutPageGroup[] {
  return buildMergedShortcutGroups(pageGroups).flatMap((group) => {
    const items: ShortcutPageRow[] = [];
    for (const item of group.items) {
      if (item.kind === "readonly") {
        items.push(item.row);
      } else if (item.anchorRow) {
        items.push(effectiveShortcutPageRow(item.anchorRow, options));
      }
    }
    if (items.length === 0) return [];
    return [{ title: group.label, ...(group.note ? { note: group.note } : {}), items }];
  });
}

function matchesMenuAccelerator(
  shortcutId: ShortcutId | undefined,
  parsed: KeyChordInput | null,
  environment: ShortcutEnvironment,
): boolean {
  if (!shortcutId || !parsed) return false;
  return menuShortcutChords(shortcutId, environment).some((chord) =>
    chordMatches(chord, parsed, environment.mac),
  );
}

/**
 * Chord matcher for global Settings search: delegates registry bindings to upstream `rowsForChord`
 * and preserves `CHORD_TIER` / `BARE_KEY_TIER`, while honoring edited/disabled bindings and
 * independent desktop menu accelerators.
 */
export function mergedChordMatcher(
  environment: ShortcutEnvironment,
  listedRows: ReadonlySet<ShortcutId>,
  defaultContext: ShortcutDefaultContext,
  platform?: ShortcutPlatform,
): SettingsSearchMatcher {
  const resolvedPlatform = platformForEnvironment(environment, platform);
  return (query) => {
    const input = parseChordQuery(query, environment.mac);
    if (!input) return null;
    const rows = rowsForChord(input, environment, listedRows);
    const keyEvent = toEditableKeyEvent(input);
    for (const shortcutId of listedRows) {
      const actionId = SHORTCUT_ID_TO_ACTION.get(shortcutId);
      if (!actionId) continue;
      if (!actionOverridesRegistryChord(actionId, resolvedPlatform, defaultContext)) continue;
      rows.delete(shortcutId);
      const enabled = isShortcutActionEnabled(actionId);
      const matchesEdited =
        enabled &&
        resolveShortcutBindings(actionId, resolvedPlatform, defaultContext).some((binding) =>
          eventMatchesShortcut(keyEvent, binding, resolvedPlatform),
        );
      if (matchesEdited || matchesMenuAccelerator(shortcutId, input, environment)) {
        rows.add(shortcutId);
      }
    }
    if (rows.size === 0) return null;
    const bare = !input.metaKey && !input.ctrlKey && !input.altKey && !input.shiftKey;
    const tier = bare ? BARE_KEY_TIER : CHORD_TIER;
    return (target) =>
      target.part === undefined &&
      target.entry.shortcutId !== undefined &&
      rows.has(target.entry.shortcutId)
        ? { tier }
        : null;
  };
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
  const upstreamById = new Map<
    ShortcutId,
    { row: ShortcutPageRow; groupTitle: string; groupNote?: string }
  >();
  for (const group of pageGroups) {
    for (const row of group.items) {
      upstreamById.set(row.shortcutId, {
        row,
        groupTitle: group.title,
        groupNote: group.note,
      });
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
    const upstream = shortcutId ? upstreamById.get(shortcutId) : undefined;
    const definition = DEFAULT_SHORTCUT_DEFINITIONS[actionId];
    return {
      kind: "editable",
      key: `action:${actionId}`,
      actionId,
      shortcutId,
      anchorRow:
        shortcutId !== undefined
          ? (upstream?.row ?? { label: definition.label, keys: [], shortcutId })
          : undefined,
      ...(upstream
        ? {
            upstreamGroupTitle: upstream.groupTitle,
            ...(upstream.groupNote ? { upstreamGroupNote: upstream.groupNote } : {}),
          }
        : {}),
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
        upstreamGroupTitle: upstreamGroup.title,
        ...(upstreamGroup.note ? { upstreamGroupNote: upstreamGroup.note } : {}),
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
    // Keep paired fork actions adjacent to their natural neighbors.
    const insertAfter: Partial<Record<ShortcutActionId, ShortcutActionId>> = {
      findFile: "commandPalette",
      openPromptSnippets: "openModelPicker",
      nextSuggestion: "previousSuggestion",
    };
    const neighbor = insertAfter[actionId];
    if (neighbor) {
      const neighborIndex = bucket.findIndex(
        (item) => item.kind === "editable" && item.actionId === neighbor,
      );
      if (neighborIndex !== -1) {
        bucket.splice(neighborIndex + 1, 0, makeEditableItem(actionId));
        continue;
      }
    }
    bucket.push(makeEditableItem(actionId));
  }

  // Order Question cards in the editor's logical flow (with upstream's number-pick row beside Select option).
  const questionItems = itemsByGroup.get("questionCard");
  if (questionItems && questionItems.length > 0) {
    const editableByAction = new Map<ShortcutActionId, MergedShortcutItem>();
    const readonlyItems: MergedShortcutItem[] = [];
    for (const item of questionItems) {
      if (item.kind === "editable") editableByAction.set(item.actionId, item);
      else readonlyItems.push(item);
    }
    const ordered: MergedShortcutItem[] = [];
    const placedReadonly = new Set<string>();
    for (const actionId of SHORTCUT_ACTION_IDS) {
      if (DEFAULT_SHORTCUT_DEFINITIONS[actionId].group !== "questionCard") continue;
      const editable = editableByAction.get(actionId);
      if (editable) ordered.push(editable);
      if (actionId === "questionCardSelectOption") {
        const pickOption = readonlyItems.find(
          (item) => item.kind === "readonly" && item.row.shortcutId === "question.pickOption",
        );
        if (pickOption) {
          ordered.push(pickOption);
          placedReadonly.add(pickOption.key);
        }
      }
    }
    for (const item of readonlyItems) {
      if (!placedReadonly.has(item.key)) ordered.push(item);
    }
    itemsByGroup.set("questionCard", ordered);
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
  if (itemId === "terminal-shortcuts" || itemId.startsWith("terminal-binding.")) return "terminal";
  if (itemId === "shortcuts-mac-key-positions") return "general";
  if (itemId === "mobile-key-bar" || itemId.startsWith("mobile-key-bar.")) return "mobile";
  for (const group of groups) {
    if (itemId === `shortcut-group.${group.id}`) return group.id;
    for (const item of group.items) {
      const shortcutId = item.kind === "editable" ? item.shortcutId : item.row.shortcutId;
      if (
        (shortcutId !== undefined && `shortcut.${shortcutId}` === itemId) ||
        (item.kind === "editable" &&
          shortcutId === undefined &&
          `shortcut-action.${item.actionId}` === itemId)
      ) {
        return group.id;
      }
    }
  }
  return null;
}

const queryWords = (text: string) => text.toLocaleLowerCase().split(/\s+/).filter(Boolean);

function editableRowMatchesExtra(
  item: Extract<MergedShortcutItem, { kind: "editable" }>,
  group: MergedShortcutGroup,
  parts: readonly string[],
  environment: ShortcutEnvironment,
  defaultContext: ShortcutDefaultContext,
  query: string,
): boolean {
  const definition = DEFAULT_SHORTCUT_DEFINITIONS[item.actionId];
  const enabled = isShortcutActionEnabled(item.actionId);

  // Preserve independent desktop menu accelerators (e.g. ⌘T, ⌘⇧A) even when the in-page row differs.
  const envParsed = parseChordQuery(query, environment.mac);
  if (matchesMenuAccelerator(item.shortcutId, envParsed, environment)) {
    return true;
  }

  // Match any platform's effective binding when a typed chord is queried (e.g. a custom or
  // platform-specific binding, or a digit chord against a Digit* pinned-session binding).
  if (enabled) {
    for (const { id: platform } of SHORTCUT_PLATFORMS) {
      const parsed = parseChordQuery(query, platform === "macos");
      if (!parsed) continue;
      const event = toEditableKeyEvent(parsed);
      const bindings = resolveShortcutBindings(item.actionId, platform, defaultContext);
      if (bindings.some((binding) => eventMatchesShortcut(event, binding, platform))) {
        return true;
      }
    }
  }

  // Match multi-word queries across label, upstream aliases/group text, note, and effective keys.
  const haystack = [
    definition.label,
    definition.note ?? "",
    item.anchorRow?.label ?? "",
    group.label,
    group.note ?? "",
    item.upstreamGroupTitle ?? "",
    item.upstreamGroupNote ?? "",
    ...SHORTCUT_PLATFORMS.flatMap(({ id: platform }) =>
      resolveShortcutBindings(item.actionId, platform, defaultContext).flatMap((binding) => [
        shortcutBindingLabels(binding, platform).join(" "),
        shortcutAriaKeys(binding, platform),
      ]),
    ),
  ]
    .join(" ")
    .toLocaleLowerCase();
  return parts.every((part) => haystack.includes(part));
}

function readonlyRowMatchesUpstreamGroup(
  item: Extract<MergedShortcutItem, { kind: "readonly" }>,
  group: MergedShortcutGroup,
  parts: readonly string[],
): boolean {
  if (!item.upstreamGroupTitle && !item.upstreamGroupNote) return false;
  const haystack = [
    item.row.label,
    group.label,
    group.note ?? "",
    item.upstreamGroupTitle ?? "",
    item.upstreamGroupNote ?? "",
    ...item.row.keys,
    ...(item.row.alternateKeys ?? []),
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
 * desktop menu accelerators, upstream group/label aliases, cross-platform overrides, row notes,
 * and the `Changed only` switch.
 */
export function filterMergedShortcutGroups(
  groups: readonly MergedShortcutGroup[],
  options: FilterMergedShortcutsOptions,
): MergedShortcutGroup[] {
  const { query, changedOnly, environment, defaultContext, preferences } = options;
  const platform = platformForEnvironment(environment, options.platform);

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

  // Map every candidate item to a FilterableShortcutRow so upstream's filterShortcutPage runs directly.
  const rowToKey = new WeakMap<FilterableShortcutRow, string>();
  const pageGroups: FilterableShortcutGroup[] = candidateGroups.map((group) => ({
    title: group.label,
    ...(group.note ? { note: group.note } : {}),
    items: group.items.map((item): FilterableShortcutRow => {
      if (item.kind === "readonly") {
        rowToKey.set(item.row, item.key);
        return item.row;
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
        !actionOverridesRegistryChord(item.actionId, platform, defaultContext);
      const row: FilterableShortcutRow = {
        label: definition.label,
        keys,
        ...(alternateKeys ? { alternateKeys } : {}),
        ...(canUseRegistryChord ? { shortcutId: item.shortcutId } : {}),
      };
      rowToKey.set(row, item.key);
      return row;
    }),
  }));

  const upstreamMatchedKeys = new Set<string>();
  for (const matchedGroup of filterShortcutPage(pageGroups, query, environment)) {
    for (const matchedRow of matchedGroup.items) {
      const key = rowToKey.get(matchedRow);
      if (key) upstreamMatchedKeys.add(key);
    }
  }

  return candidateGroups.flatMap((group) => {
    const items = group.items.filter((item) => {
      if (upstreamMatchedKeys.has(item.key)) return true;
      if (item.kind === "editable") {
        return editableRowMatchesExtra(item, group, parts, environment, defaultContext, query);
      }
      return readonlyRowMatchesUpstreamGroup(item, group, parts);
    });
    return items.length > 0 ? [{ ...group, items }] : [];
  });
}
