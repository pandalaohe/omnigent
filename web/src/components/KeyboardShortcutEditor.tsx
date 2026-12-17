import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Fragment, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { PlusIcon, RotateCcwIcon, SearchIcon, Trash2Icon } from "lucide-react";

import { Kbd, useKeyboardShortcutsVersion } from "@/components/KeyboardShortcut";
import { TerminalBarEditor } from "@/components/settings/TerminalBarEditor";
import {
  useShortcutPageContext,
  useShortcutPageGroups,
} from "@/components/KeyboardShortcutsDialog";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { SettingRow } from "@/components/SettingsFields";
import { SessionNavigationSettings } from "@/components/SessionNavigationSettings";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { menuCanBind } from "@/lib/nativeMenuShortcuts";
import { snippetDisplayTitle } from "@/lib/promptSnippetMatch";
import { findSnippetConflictsForAppShortcut } from "@/lib/promptSnippetShortcuts";
import { interfaceText } from "@/lib/interfaceText";
import { escapeForDisplay, unescapeFromDisplay } from "@/lib/keySequence";
import { useMobileAssistantPreferences } from "@/lib/mobileAssistantPreferences";
import { useLocation, useNavigate, useNavigationType } from "@/lib/routing";
import { currentShortcutEnvironment } from "@/lib/shortcuts/registry";
import { canonicalJsonValue } from "@/lib/terminalKeyBar";
import {
  availableAction,
  chordForSequence,
  resolveTerminalKeys,
  type TerminalKeyRowV2,
} from "@/lib/terminalKeys";
import {
  DEFAULT_TERMINAL_PASTE_BOX_MODE,
  defaultTerminalModifierMap,
  readTerminalKeyboardPreferences,
  terminalBindingsFor,
  terminalPasteBoxModeFor,
  TERMINAL_BINDING_IDS,
  TERMINAL_BINDINGS,
  writeTerminalKeyboardChange,
  type TerminalBindingId,
  type TerminalPasteBoxMode,
} from "@/lib/terminalKeyboardPreferences";
import type { TerminalKeyboardChange } from "@/lib/terminalKeyboardChanges";
import {
  DEFAULT_SHORTCUT_DEFINITIONS,
  currentShortcutPlatform,
  defaultShortcutAlternates,
  defaultShortcutBindings,
  deleteShortcutPlatformOverride,
  eventMatchesShortcut,
  findShortcutConflicts,
  fixedEditorShortcut,
  hasShortcutBindingOverride,
  isShortcutActionEnabled,
  logicalKeyEvent,
  macWindowsKeyPositionNotes,
  readKeyboardShortcutPreferences,
  readMacWindowsKeyPositions,
  resetShortcutPreference,
  shortcutAriaKeys,
  shortcutBindingLabels,
  shortcutChordFromEvent,
  shortcutEventFromLogicalKey,
  setShortcutRecordingActive,
  terminalModifierPreset,
  TERMINAL_MODIFIER_PRESETS,
  writeMacWindowsKeyPositions,
  writeShortcutPreference,
  type ShortcutActionId,
  type ModifierMap,
  type ModifierRole,
  type ShortcutChord,
  type ShortcutDefaultContext,
  type ShortcutPlatform,
} from "@/lib/keyboardShortcutPreferences";
import { USER_PREFERENCES_PATCH_REJECTED_EVENT } from "@/lib/userPreferencesSync";
import {
  DEFAULT_OPEN_SHORTCUT_GROUPS,
  SHORTCUT_PLATFORMS,
  buildMergedShortcutGroups,
  filterMergedShortcutGroups,
  findGroupIdForSettingsItem,
  isShortcutActionChanged,
  toEditableKeyEvent,
} from "@/pages/settings/mergedShortcuts";
import {
  MAC_KEY_POSITIONS_ENTRY,
  SHORTCUT_FILTER_ENTRY,
  SHORTCUT_GROUP_ENTRIES,
  TERMINAL_SHORTCUTS_ENTRY,
  TERMINAL_BINDING_ENTRIES,
  SHORTCUT_CATEGORIES,
  SHORTCUT_CATEGORIES_ENTRY,
  SHORTCUTS_SEARCH_ENTRY,
} from "@/pages/settings/search/catalog/shortcuts";
import { parseChordQuery } from "@/pages/settings/search/chordQuery";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import {
  parseSettingsHash,
  settingsControlId,
  settingsControlProps,
} from "@/pages/settings/search/settingsControl";
import { settingsOverlayProps } from "@/pages/settings/search/settingsOwnership";
import { editableShortcutSettingsEntry } from "@/pages/settings/search/shortcutEntries";
import { ShortcutSettingsRow } from "@/pages/settings/search/ShortcutSettingsRow";

const EMPTY_FOLDED_GROUPS: ReadonlySet<string> = new Set();
const TERMINAL_GROUP_LABEL = "Terminal";
const TERMINAL_MODIFIER_MAP_LABEL = "Hardware modifier mapping";
const TERMINAL_PASTE_BOX_LABEL = "Paste box";
const TERMINAL_MODIFIER_PRESET_LABELS = {
  byName: "By name",
  altAsCmd: "Alt as Cmd",
  swapAltCmd: "Swap Alt and Cmd",
  custom: "Custom",
} as const;
const TERMINAL_PHYSICAL_MODIFIERS = [
  ["ctrl", "Physical Ctrl"],
  ["alt", "Physical Alt / Option"],
  ["meta", "Physical Win / Cmd / Super"],
] as const;
const TERMINAL_PHYSICAL_NAMES = {
  macos: { ctrl: "Ctrl", alt: "Option", meta: "Cmd" },
  windows: { ctrl: "Ctrl", alt: "Alt", meta: "Win" },
  linux: { ctrl: "Ctrl", alt: "Alt", meta: "Super" },
} satisfies Record<ShortcutPlatform, Record<keyof ModifierMap, string>>;
const TERMINAL_SELECT_CLASS = "h-9 rounded-md border border-border bg-background px-2 text-ui";
const TERMINAL_PASTE_BOX_LABELS = {
  always: "Always",
  whenBlocked: "When clipboard is blocked",
  never: "Never",
} satisfies Record<TerminalPasteBoxMode, string>;

type ShortcutCategory = (typeof SHORTCUT_CATEGORIES)[number]["id"];

function shortcutCategoryForGroup(groupId: string): ShortcutCategory {
  return SHORTCUT_CATEGORIES.find(({ id }) => id === groupId)?.id ?? "menus";
}

const EMPTY_FILTERS = { search: "", changedOnly: false };
const MOBILE_KEY_SURFACES = ["shell", "native"] as const;
const DEFAULT_MOBILE_KEYS = resolveTerminalKeys({}).keys;

function mobileKeySearchTerms(
  key: TerminalKeyRowV2["keys"][number],
  platform: ShortcutPlatform,
): string[] {
  const action = availableAction(key);
  const bindingNames = (chord: ShortcutChord) => [
    shortcutAriaKeys(chord, platform),
    shortcutBindingLabels(chord, platform).join(" "),
  ];
  switch (action?.type) {
    case "send": {
      const sequence = unescapeFromDisplay(action.send);
      const terms = [key.label, action.send, escapeForDisplay(sequence)];
      const chord = chordForSequence(sequence);
      if (chord) return [...terms, ...bindingNames(chord)];
      // Terminal recording stores a printable Alt chord as Escape plus the character.
      const altKey = sequence.startsWith("\x1b") ? sequence.slice(1) : "";
      if (/^\P{C}$/u.test(altKey)) terms.push(`Alt+${altKey === " " ? "Space" : altKey}`);
      return terms;
    }
    case "combo":
      return [key.label, ...bindingNames(action.chord)];
    case "legacy":
      return [
        key.label,
        ...(action.key.kind === "key" ? bindingNames(action.key.chord) : [action.key.text]),
      ];
    case "special":
      return [key.label, action.special === "esc" ? "Escape" : action.special];
    case "clipboard":
      return [key.label, action.op];
    default:
      return [key.label];
  }
}

function remappedTerminalBindingLabels(
  binding: ShortcutChord,
  map: ModifierMap,
  platform: ShortcutPlatform,
): string[] {
  const roleForModifier = {
    control: "ctrl",
    alt: "alt",
    meta: "cmd",
    primary: platform === "macos" ? "cmd" : "ctrl",
  } as const;
  const roles = new Set(
    binding.modifiers.flatMap((modifier) =>
      modifier === "shift" ? [] : [roleForModifier[modifier]],
    ),
  );
  let choices: (keyof ModifierMap)[][] = [[]];
  for (const role of roles) {
    const sources = TERMINAL_PHYSICAL_MODIFIERS.filter(([physical]) => map[physical] === role);
    choices = choices.flatMap((choice) => sources.map(([physical]) => [...choice, physical]));
  }
  const [key] = shortcutBindingLabels({ ...binding, modifiers: [] }, platform);
  const shift = binding.modifiers.includes("shift") ? ["Shift"] : [];
  return choices
    .filter((choice) =>
      choice.some((physical) => map[physical] !== TERMINAL_MODIFIER_PRESETS.byName[physical]),
    )
    .filter(
      (choice) => platform !== "windows" || !(choice.includes("ctrl") && choice.includes("alt")),
    )
    .map((choice) => {
      const modifiers = TERMINAL_PHYSICAL_MODIFIERS.filter(([physical]) =>
        choice.includes(physical),
      );
      return [
        ...modifiers.map(([physical]) => TERMINAL_PHYSICAL_NAMES[platform][physical]),
        ...shift,
        key,
      ].join("+");
    });
}

function terminalSaveError(result: ReturnType<typeof writeTerminalKeyboardChange>) {
  if (result === "saved") return null;
  if (result === "too-large")
    return "Too large to sync. Your preferences would exceed the 256 KiB limit.";
  return "Could not save terminal keyboard settings.";
}

/** All writes, including restoring a default, must leave a usable shortcut. */
function shortcutChangeError(
  action: ShortcutActionId,
  context: ShortcutDefaultContext,
  changes: { platform: ShortcutPlatform; bindings: ShortcutChord[]; restoring?: boolean }[],
  key?: string,
): string | null {
  const conflicts = new Set<string>();
  const scope = DEFAULT_SHORTCUT_DEFINITIONS[action].scope;
  for (const { platform, bindings, restoring } of changes) {
    // Preferences sync across clients, even when recorded in a browser.
    if (bindings.some(({ code }) => !menuCanBind(action, code))) {
      return "The desktop menu cannot use this key. Choose another shortcut.";
    }
    if (scope === "fileEditor" || scope === "global") {
      for (const binding of bindings) {
        const fixed = fixedEditorShortcut(binding, platform, key);
        if (fixed) conflicts.add(fixed);
      }
    }
    for (const other of findShortcutConflicts(action, bindings, platform, context)) {
      // Contextual stock combinations may intentionally overlap, but restoring
      // one must never take a key the user has reassigned to another action.
      if (restoring && !hasShortcutBindingOverride(other, platform)) continue;
      conflicts.add(DEFAULT_SHORTCUT_DEFINITIONS[other].label);
    }
    for (const snippet of findSnippetConflictsForAppShortcut(action, bindings, platform)) {
      conflicts.add(`Saved prompt: ${snippetDisplayTitle(snippet)}`);
    }
  }
  return conflicts.size ? `That shortcut is already used by ${[...conflicts].join(", ")}.` : null;
}

type RecordingTarget =
  | { actionId: ShortcutActionId; platform: ShortcutPlatform | null }
  | { terminalId: TerminalBindingId; platform: ShortcutPlatform };

function normalizeRecordedPrimary(chord: ShortcutChord): ShortcutChord {
  const platform = currentShortcutPlatform();
  const primaryModifier = platform === "macos" ? "meta" : "control";
  if (!chord.modifiers.includes(primaryModifier)) return chord;
  return {
    ...chord,
    modifiers: chord.modifiers.map((modifier) =>
      modifier === primaryModifier ? "primary" : modifier,
    ),
  };
}

function ShortcutBindingButton({
  label,
  platform,
  bindings,
  recording,
  onRecord,
  terminal = false,
  controlProps,
}: {
  label: string;
  platform: ShortcutPlatform | null;
  bindings: ShortcutChord[];
  recording: boolean;
  onRecord: () => void;
  terminal?: boolean;
  controlProps?: { "data-settings-control": string };
}) {
  const displayPlatform = platform ?? currentShortcutPlatform();
  const targetLabel = platform
    ? `${SHORTCUT_PLATFORMS.find((entry) => entry.id === platform)?.label} shortcut`
    : "common shortcut";
  return (
    <button
      type="button"
      {...controlProps}
      onClick={onRecord}
      aria-label={`Record ${targetLabel} for ${label}`}
      aria-pressed={recording}
      className="phone-hit-area relative flex min-h-7 items-center justify-end gap-1 rounded-md px-1.5 outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring phone:min-h-11 phone:min-w-11"
    >
      {recording ? (
        <span className="animate-pulse text-sm text-primary">Press shortcut…</span>
      ) : bindings.length === 0 ? (
        <span className="text-sm text-muted-foreground">Not set</span>
      ) : (
        bindings.flatMap((binding, bindingIndex) =>
          shortcutBindingLabels(binding, displayPlatform).map((keyLabel) => (
            <Kbd key={`${bindingIndex}-${keyLabel}`}>
              {terminal && keyLabel === "Meta" ? "Cmd" : keyLabel}
            </Kbd>
          )),
        )
      )}
    </button>
  );
}

function platformLabel(platform: ShortcutPlatform): string {
  return SHORTCUT_PLATFORMS.find((entry) => entry.id === platform)?.label ?? platform;
}

export function KeyboardShortcutEditor() {
  useKeyboardShortcutsVersion();
  const mobilePreferences = useMobileAssistantPreferences();
  const terminalPreferences = readTerminalKeyboardPreferences();
  const [terminalPlatform, setTerminalPlatform] = useState(currentShortcutPlatform);
  const pasteBoxDescriptionId = useId();
  const [editingCustomMap, setEditingCustomMap] = useState(false);
  const [recording, setRecording] = useState<RecordingTarget | null>(null);
  const [error, setError] = useState<string | null>(null);

  const pageContext = useShortcutPageContext();
  const pageGroups = useShortcutPageGroups();
  const mergedGroups = buildMergedShortcutGroups(pageGroups, pageContext);

  const [userOpenGroups, setUserOpenGroups] = useState<Record<string, boolean>>({});
  const [searchFoldedGroups, setSearchFoldedGroups] =
    useState<ReadonlySet<string>>(EMPTY_FOLDED_GROUPS);

  const location = useLocation();
  const navigate = useNavigate();
  const navigationType = useNavigationType();
  const hashTarget = parseSettingsHash(location.hash);
  const targetGroup = hashTarget ? findGroupIdForSettingsItem(mergedGroups, hashTarget.id) : null;
  const requested = new URLSearchParams(location.search).get("tab");
  const legacy = location.pathname.split("/").filter(Boolean).at(-1);
  const defaultCategory =
    legacy === "navigation" ? "navigation" : legacy === "mobile-controls" ? "mobile" : "general";
  const category = targetGroup
    ? shortcutCategoryForGroup(targetGroup)
    : (SHORTCUT_CATEGORIES.find(({ id }) => id === requested)?.id ?? defaultCategory);
  const tabListRef = useRef<HTMLDivElement>(null);
  const selectedTabRef = useRef<HTMLButtonElement>(null);
  const [filtersByLocation, setFiltersByLocation] = useState<
    ReadonlyMap<string, typeof EMPTY_FILTERS>
  >(() => new Map());
  const { search, changedOnly } = filtersByLocation.get(location.key) ?? EMPTY_FILTERS;
  const updateFilters = (next: typeof EMPTY_FILTERS) => {
    setFiltersByLocation((previous) => {
      const filters = new Map(previous);
      if (next.search || next.changedOnly) filters.set(location.key, next);
      else filters.delete(location.key);
      return filters;
    });
    setSearchFoldedGroups(EMPTY_FOLDED_GROUPS);
  };

  // A Settings search result owns the category and row on arrival. Local filters
  // belong to the history entry they were entered on, so Back can restore them.
  const [revealed, setRevealed] = useState<{ key: string; group: string | null }>({
    key: location.key,
    group: null,
  });
  if (revealed.key !== location.key || (targetGroup && revealed.group !== targetGroup)) {
    const moved = revealed.key !== location.key;
    setRevealed({ key: location.key, group: targetGroup });
    if (moved) {
      setSearchFoldedGroups(EMPTY_FOLDED_GROUPS);
      setRecording(null);
      // Fresh reveals use a new location key. A POP may revisit a hash whose
      // entry already has local filters, so keep the incoming entry's snapshot.
      if (navigationType === "REPLACE" && filtersByLocation.has(revealed.key)) {
        const filters = new Map(filtersByLocation);
        filters.delete(revealed.key);
        setFiltersByLocation(filters);
      }
    }
    if (targetGroup) {
      setUserOpenGroups((previous) =>
        previous[targetGroup] === true ? previous : { ...previous, [targetGroup]: true },
      );
    }
  }

  useEffect(() => {
    const onRejected = (event: Event) => {
      const rejection = (event as CustomEvent<{ terminalKeyboard?: boolean; detail?: string }>)
        .detail;
      if (rejection?.terminalKeyboard) {
        setError(rejection.detail ?? "Could not save terminal keyboard settings.");
      }
    };
    window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, onRejected);
    return () => window.removeEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, onRejected);
  }, []);

  const preferences = readKeyboardShortcutPreferences();
  const contextKey = JSON.stringify(pageContext);
  const defaultContext = useMemo(() => {
    const page = JSON.parse(contextKey) as typeof pageContext;
    return {
      submitWithModEnter: page.submitWithModEnter,
      nativeShell: page.native,
      desktopMenu: page.desktopCommands,
      goMenu: currentShortcutEnvironment().goMenu,
      page,
    };
  }, [contextKey]);
  const defaultsFor = (
    actionId: ShortcutActionId,
    platform: ShortcutPlatform = currentShortcutPlatform(),
  ) => defaultShortcutBindings(actionId, defaultContext, platform);

  const stopRecording = () => {
    setShortcutRecordingActive(false);
    setRecording(null);
  };

  const trimmedSearch = search.trim();
  const forceOpen = trimmedSearch !== "" || changedOnly;

  useLayoutEffect(() => {
    const list = tabListRef.current;
    const tab = selectedTabRef.current;
    if (forceOpen || !list || !tab || !list.clientWidth) return;
    const bounds = list.getBoundingClientRect();
    const selected = tab.getBoundingClientRect();
    if (selected.left < bounds.left + 4) list.scrollLeft += selected.left - bounds.left - 4;
    else if (selected.right > bounds.right - 4)
      list.scrollLeft += selected.right - bounds.right + 4;
  }, [category, forceOpen]);

  const isGroupOpen = (groupId: string) =>
    forceOpen
      ? !searchFoldedGroups.has(groupId)
      : (userOpenGroups[groupId] ?? DEFAULT_OPEN_SHORTCUT_GROUPS.has(groupId));

  const toggleGroup = (groupId: string) => {
    const nextOpen = !isGroupOpen(groupId);
    if (!nextOpen) {
      if (groupId === "terminal" && recording !== null && "terminalId" in recording) {
        stopRecording();
      } else if (
        recording !== null &&
        "actionId" in recording &&
        DEFAULT_SHORTCUT_DEFINITIONS[recording.actionId].group === groupId
      ) {
        stopRecording();
      }
    }
    if (forceOpen) {
      setSearchFoldedGroups((previous) => {
        const nextFolded = new Set(previous);
        if (nextOpen) nextFolded.delete(groupId);
        else nextFolded.add(groupId);
        return nextFolded;
      });
    } else {
      setUserOpenGroups((previous) => ({ ...previous, [groupId]: nextOpen }));
    }
  };

  const shortcutEnvironment = currentShortcutEnvironment({
    native: pageContext.native,
    desktopMenu: pageContext.desktopCommands,
    submitWithModEnter: pageContext.submitWithModEnter,
  });
  const visibleGroups = filterMergedShortcutGroups(mergedGroups, {
    query: search,
    changedOnly,
    environment: shortcutEnvironment,
    defaultContext,
    preferences,
  });

  const normalizeSearch = (value: string) =>
    value
      .toLowerCase()
      .replace(/⌘|command|meta/g, "cmd")
      .replace(/⌃|control/g, "ctrl")
      .replace(/⇧/g, "shift")
      .replace(/⌥|option/g, "alt")
      .replace(/[\s+]+/g, "");
  const query = normalizeSearch(trimmedSearch);
  const queryParts = trimmedSearch.toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const matchesText = (values: readonly string[]) => {
    if (!query) return true;
    if (values.some((value) => normalizeSearch(value).includes(query))) return true;
    const joined = values.join(" ").toLocaleLowerCase();
    return queryParts.length > 0 && queryParts.every((part) => joined.includes(part));
  };

  const terminalMap =
    terminalPreferences.modifierMap?.[terminalPlatform] ??
    defaultTerminalModifierMap(terminalPlatform);
  const terminalPreset = terminalModifierPreset(terminalMap);
  const physicalNames = TERMINAL_PHYSICAL_NAMES[terminalPlatform];
  const roleNames = { ctrl: "Ctrl", alt: physicalNames.alt, cmd: "Command" };
  const terminalMapHints = TERMINAL_PHYSICAL_MODIFIERS.flatMap(([physical]) =>
    terminalMap[physical] === TERMINAL_MODIFIER_PRESETS.byName[physical]
      ? []
      : [`${physicalNames[physical]} acts as ${roleNames[terminalMap[physical]]}.`],
  );
  if (terminalPlatform === "windows" && terminalPreset === "altAsCmd") {
    terminalMapHints.push("Unassigned Alt shortcuts keep their original terminal input.");
  }
  const mapChanged =
    terminalPreset !== terminalModifierPreset(defaultTerminalModifierMap(terminalPlatform));
  const matchesTerminalMap =
    (!changedOnly || mapChanged) &&
    matchesText([
      TERMINAL_GROUP_LABEL,
      TERMINAL_MODIFIER_MAP_LABEL,
      ...Object.values(TERMINAL_MODIFIER_PRESET_LABELS),
      ...terminalMapHints,
    ]);
  const pasteBoxMode = terminalPasteBoxModeFor(terminalPreferences, terminalPlatform);
  const matchesPasteBox =
    (!changedOnly || pasteBoxMode !== DEFAULT_TERMINAL_PASTE_BOX_MODE) &&
    matchesText([
      TERMINAL_GROUP_LABEL,
      TERMINAL_PASTE_BOX_LABEL,
      ...Object.values(TERMINAL_PASTE_BOX_LABELS),
    ]);
  const terminalParsedChord = trimmedSearch
    ? parseChordQuery(trimmedSearch, terminalPlatform === "macos")
    : null;
  const terminalParsedEvent = terminalParsedChord ? toEditableKeyEvent(terminalParsedChord) : null;
  const terminalRows = TERMINAL_BINDING_IDS.filter((id) => {
    const binding = terminalPreferences.bindings?.[id];
    if (changedOnly && !binding?.common && !binding?.platformOverrides?.[terminalPlatform])
      return false;
    const chords = terminalBindingsFor(terminalPreferences, id, terminalPlatform);
    const physicalBindings = chords.flatMap((chord) =>
      remappedTerminalBindingLabels(chord, terminalMap, terminalPlatform),
    );
    if (
      terminalParsedEvent &&
      chords.some((chord) => eventMatchesShortcut(terminalParsedEvent, chord, terminalPlatform))
    ) {
      return true;
    }
    if (
      terminalParsedChord &&
      physicalBindings.some((physical) => {
        const parsedPhysical = parseChordQuery(physical, terminalPlatform === "macos");
        return (
          parsedPhysical !== null &&
          parsedPhysical.key.toLocaleLowerCase() === terminalParsedChord.key.toLocaleLowerCase() &&
          parsedPhysical.metaKey === terminalParsedChord.metaKey &&
          parsedPhysical.ctrlKey === terminalParsedChord.ctrlKey &&
          parsedPhysical.altKey === terminalParsedChord.altKey &&
          parsedPhysical.shiftKey === terminalParsedChord.shiftKey
        );
      })
    ) {
      return true;
    }
    return matchesText([
      TERMINAL_GROUP_LABEL,
      TERMINAL_BINDINGS[id].label,
      ...physicalBindings,
      ...chords.flatMap((chord) => [
        shortcutBindingLabels(chord, terminalPlatform).join(" "),
        shortcutAriaKeys(chord, terminalPlatform),
      ]),
    ]);
  });
  const showTerminalGroup = matchesTerminalMap || matchesPasteBox || terminalRows.length > 0;
  const mobileControlsLabel = interfaceText("shortcutsMobileControls");
  const mobileControlsDescription = interfaceText("shortcutsMobileControlsDescription");
  const mobileKeys = useMemo(
    () => resolveTerminalKeys({ ...mobilePreferences }).keys,
    [mobilePreferences],
  );
  const categoryTerms = [mobileControlsLabel, mobileControlsDescription];
  const mobileSearchPlatform = currentShortcutPlatform();
  const matchingMobileSurfaces = forceOpen
    ? MOBILE_KEY_SURFACES.filter((surface) => {
        const layout = mobileKeys[surface];
        if (
          changedOnly &&
          JSON.stringify(canonicalJsonValue(layout)) ===
            JSON.stringify(canonicalJsonValue(DEFAULT_MOBILE_KEYS[surface]))
        )
          return false;
        return (
          matchesText(categoryTerms) ||
          [layout.top, layout.bottom].some((row) =>
            row.keys.some((key) =>
              matchesText([...categoryTerms, ...mobileKeySearchTerms(key, mobileSearchPlatform)]),
            ),
          )
        );
      })
    : undefined;
  const mobileControlsMatch = !matchingMobileSurfaces || matchingMobileSurfaces.length > 0;
  const showMacKeyPositions =
    currentShortcutPlatform() === "macos" &&
    (!forceOpen ||
      ((!changedOnly || readMacWindowsKeyPositions()) &&
        matchesText(["General", "Use Windows key positions"])));

  const saveTerminalChange = (change: TerminalKeyboardChange) => {
    setError(terminalSaveError(writeTerminalKeyboardChange(change)));
  };
  const saveTerminalMap = (map: typeof terminalMap) => {
    stopRecording();
    saveTerminalChange({ platform: terminalPlatform, field: "modifierMap", value: map });
  };
  const isChanged = (actionId: ShortcutActionId) => isShortcutActionChanged(preferences, actionId);

  const startRecording = (target: RecordingTarget) => {
    setError(null);
    setShortcutRecordingActive(true);
    setRecording(target);
  };

  useEffect(() => {
    if (!recording) return;
    // Replacing one recording target runs the old listener's cleanup first.
    setShortcutRecordingActive(true);
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.repeat ||
        isImeCompositionKeyEvent({ nativeEvent: event }) ||
        event.key === "Process"
      )
        return;
      if ("terminalId" in recording) {
        const platform = currentShortcutPlatform();
        const current = readTerminalKeyboardPreferences();
        const logical = logicalKeyEvent(
          event,
          current.modifierMap?.[platform] ?? defaultTerminalModifierMap(platform),
          platform,
        );
        if ("passthrough" in logical) {
          if (logical.passthrough === "altgr")
            setError("AltGr types a character and cannot be recorded as a terminal shortcut.");
          return;
        }
        const input = shortcutEventFromLogicalKey(logical);
        const chord = shortcutChordFromEvent(input);
        if (!chord || event.key === "Unidentified") return;
        event.preventDefault();
        event.stopPropagation();
        const { terminalId, platform: target } = recording;
        const conflict = TERMINAL_BINDING_IDS.find(
          (id) =>
            id !== terminalId &&
            terminalBindingsFor(current, id, target).some((binding) =>
              eventMatchesShortcut(input, binding, target),
            ),
        );
        if (conflict) {
          setError(`That shortcut is already used by ${TERMINAL_BINDINGS[conflict].label}.`);
          return;
        }
        const result = writeTerminalKeyboardChange({
          platform: target,
          field: terminalId,
          value: [chord],
        });
        setError(terminalSaveError(result));
        if (result === "saved") {
          setShortcutRecordingActive(false);
          setRecording(null);
        }
        return;
      }
      if (event.getModifierState("AltGraph")) return;
      const recordedChord = shortcutChordFromEvent(event);
      if (!recordedChord) return;
      const normalizedChord = normalizeRecordedPrimary(recordedChord);
      const usesDigitRange =
        recording.actionId === "pinnedSession" || recording.actionId === "workspace.tab";
      if (usesDigitRange && !/^Digit[1-9]$/.test(recordedChord.code)) {
        event.preventDefault();
        event.stopPropagation();
        setError(
          `${DEFAULT_SHORTCUT_DEFINITIONS[recording.actionId].label} must use a number key from 1 to 9.`,
        );
        setShortcutRecordingActive(false);
        setRecording(null);
        return;
      }
      if (recording.actionId === "recentSessions") {
        const holdsModifier = (["control", "meta", "alt"] as const).some((modifier) =>
          recordedChord.modifiers.includes(modifier),
        );
        const refusal = recordedChord.modifiers.includes("shift")
          ? "Switch recent sessions uses Shift to go back."
          : !holdsModifier
            ? "Switch recent sessions needs a modifier to hold."
            : null;
        if (refusal) {
          event.preventDefault();
          event.stopPropagation();
          setError(refusal);
          setShortcutRecordingActive(false);
          setRecording(null);
          return;
        }
      }
      if (
        (recording.actionId === "session.recent" ||
          recording.actionId === "session.recentReverse") &&
        !recordedChord.modifiers.includes("control")
      ) {
        event.preventDefault();
        event.stopPropagation();
        setError("Hold Control while cycling recent sessions.");
        setShortcutRecordingActive(false);
        setRecording(null);
        return;
      }
      const chord = usesDigitRange ? { ...normalizedChord, code: "Digit*" } : normalizedChord;
      event.preventDefault();
      event.stopPropagation();

      const platforms = recording.platform
        ? [recording.platform]
        : SHORTCUT_PLATFORMS.map(({ id }) => id);
      const refusal = shortcutChangeError(
        recording.actionId,
        defaultContext,
        platforms.map((platform) => ({ platform, bindings: [chord] })),
        event.key,
      );
      if (refusal) {
        setError(refusal);
        setShortcutRecordingActive(false);
        setRecording(null);
        return;
      }

      const current = readKeyboardShortcutPreferences().actions[recording.actionId] ?? {};
      if (recording.platform) {
        writeShortcutPreference(recording.actionId, {
          ...current,
          platformOverrides: {
            ...current.platformOverrides,
            [recording.platform]: [chord],
          },
        });
      } else {
        writeShortcutPreference(recording.actionId, { ...current, common: [chord] });
      }
      setError(null);
      setShortcutRecordingActive(false);
      setRecording(null);
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("keydown", onKeyDown, true);
      setShortcutRecordingActive(false);
    };
  }, [defaultContext, recording]);

  const addPlatformOverride = (actionId: ShortcutActionId, platform: ShortcutPlatform) => {
    const current = readKeyboardShortcutPreferences().actions[actionId] ?? {};
    writeShortcutPreference(actionId, {
      ...current,
      platformOverrides: {
        ...current.platformOverrides,
        [platform]: current.common ?? defaultsFor(actionId, platform),
      },
    });
    setError(null);
  };

  const restore = (actionId: ShortcutActionId, platform?: ShortcutPlatform, inherit = false) => {
    const current = readKeyboardShortcutPreferences().actions[actionId] ?? {};
    const changes = (platform ? [platform] : SHORTCUT_PLATFORMS.map(({ id }) => id)).map(
      (target) => ({
        platform: target,
        bindings:
          inherit && current.common
            ? current.common
            : [
                ...defaultsFor(actionId, target),
                ...(!platform || inherit
                  ? defaultShortcutAlternates(actionId, target, defaultContext)
                  : []),
              ],
        restoring: !inherit || !current.common,
      }),
    );
    const refusal = shortcutChangeError(actionId, defaultContext, changes);
    setError(refusal);
    if (refusal) return;
    if (!platform) return resetShortcutPreference(actionId);
    if (inherit) return deleteShortcutPlatformOverride(actionId, platform);
    writeShortcutPreference(actionId, {
      ...current,
      platformOverrides: {
        ...current.platformOverrides,
        [platform]: defaultsFor(actionId, platform),
      },
    });
  };

  const setEnabled = (actionId: ShortcutActionId, enabled: boolean) => {
    const current = readKeyboardShortcutPreferences().actions[actionId] ?? {};
    if (enabled) {
      const labels = new Set<string>();
      for (const { id: platform } of SHORTCUT_PLATFORMS) {
        const bindings =
          current.platformOverrides?.[platform] ??
          current.common ??
          defaultsFor(actionId, platform);
        for (const snippet of findSnippetConflictsForAppShortcut(actionId, bindings, platform)) {
          labels.add(`Saved prompt: ${snippetDisplayTitle(snippet)}`);
        }
      }
      if (labels.size > 0) {
        setError(`That shortcut is already used by ${[...labels].join(", ")}.`);
        return;
      }
    }
    const { enabled: _removed, ...rest } = current;
    writeShortcutPreference(actionId, enabled ? rest : { ...rest, enabled: false });
    setError(null);
  };

  const toolbar = (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-3">
        <SettingsItem entry={SHORTCUTS_SEARCH_ENTRY} className="min-w-44 flex-1">
          <span className="sr-only">{SHORTCUTS_SEARCH_ENTRY.label}</span>
          <div className="flex h-9 items-center gap-2 rounded-lg border border-border px-2.5">
            <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
            <input
              type="search"
              value={search}
              onFocus={stopRecording}
              onChange={(event) => {
                stopRecording();
                updateFilters({ search: event.target.value, changedOnly });
              }}
              onKeyDown={(event) => {
                // An IME's Escape cancels its composition, not the committed query.
                if (event.key === "Escape" && search !== "" && !isImeCompositionKeyEvent(event)) {
                  event.preventDefault();
                  stopRecording();
                  updateFilters({ search: "", changedOnly });
                }
              }}
              {...settingsControlProps(SHORTCUTS_SEARCH_ENTRY, "search")}
              placeholder={interfaceText("shortcutsSearchPlaceholder")}
              data-testid="shortcuts-search"
              className="min-w-0 flex-1 bg-transparent text-ui outline-none placeholder:text-muted-foreground/50"
            />
          </div>
        </SettingsItem>
        <SettingsItem entry={SHORTCUT_FILTER_ENTRY}>
          <label className="flex shrink-0 items-center gap-2 text-ui">
            <Switch
              {...settingsControlProps(SHORTCUT_FILTER_ENTRY, "toggle")}
              aria-label="Changed only"
              checked={changedOnly}
              onCheckedChange={(value) => {
                stopRecording();
                updateFilters({ search, changedOnly: value });
              }}
            />
            Changed only
          </label>
        </SettingsItem>
      </div>
      <p className="mb-2 text-sm text-muted-foreground">Click a shortcut to record.</p>
      {error ? (
        <p
          role="alert"
          className="mb-3 rounded-md bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          {error}
        </p>
      ) : null}
    </div>
  );

  const renderCategory = (categoryId: ShortcutCategory, groups: typeof visibleGroups) => (
    <>
      {categoryId === "general" && showMacKeyPositions && (
        <SettingsItem
          entry={MAC_KEY_POSITIONS_ENTRY}
          className="mb-4 rounded-xl border border-border bg-card px-3 py-2"
        >
          <SettingRow
            label="Use Windows key positions"
            hint="Default shortcuts use ⌘ where Windows uses Alt, and ⌃ where Windows uses Ctrl. Shortcuts you record yourself stay as recorded."
          >
            <Switch
              {...settingsControlProps(MAC_KEY_POSITIONS_ENTRY, "toggle")}
              checked={readMacWindowsKeyPositions()}
              onCheckedChange={(checked) => writeMacWindowsKeyPositions(checked)}
              aria-label="Use Windows key positions"
            />
          </SettingRow>
        </SettingsItem>
      )}
      {groups.map((group) => (
        <SettingsItem
          key={group.id}
          className="last:[&>details]:mb-0"
          entry={SHORTCUT_GROUP_ENTRIES.find((entry) => entry.id === `shortcut-group.${group.id}`)}
        >
          <details
            key={group.id}
            open={isGroupOpen(group.id)}
            className="mb-2 rounded-xl border border-border bg-card px-3 py-2"
          >
            <summary
              {...(SHORTCUT_GROUP_ENTRIES.find((entry) => entry.id === `shortcut-group.${group.id}`)
                ? { "data-settings-control": `shortcut-group.${group.id}:disclosure` }
                : {})}
              className="cursor-pointer select-none text-ui font-medium"
              onClick={(event) => {
                event.preventDefault();
                toggleGroup(group.id);
              }}
            >
              {group.label}
              {group.note ? (
                <span className="ml-1.5 font-normal text-muted-foreground/70">· {group.note}</span>
              ) : null}
            </summary>
            <ul className="mt-1">
              {group.items.map((item) => {
                if (item.kind === "readonly") {
                  return (
                    <ShortcutSettingsRow
                      key={item.key}
                      row={item.row}
                      group={{ title: group.label }}
                      className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 py-2 last:border-b-0 last:pb-0 @[40rem]/settings:py-1.5 @[40rem]/settings:last:pb-0"
                    >
                      <span className="min-w-32 flex-1 text-ui text-foreground">
                        {item.row.label}
                      </span>
                      <span className="flex shrink-0 items-center gap-1">
                        {item.row.keys.map((key) => (
                          <Fragment key={`${item.key}-${key}`}>
                            <Kbd>{key}</Kbd>
                          </Fragment>
                        ))}
                        {item.row.alternateKeys ? (
                          <>
                            <span className="px-0.5 text-sm text-muted-foreground/70">or</span>
                            {item.row.alternateKeys.map((key) => (
                              <Kbd key={`${item.key}-alternate-${key}`}>{key}</Kbd>
                            ))}
                          </>
                        ) : null}
                      </span>
                    </ShortcutSettingsRow>
                  );
                }

                const definition = DEFAULT_SHORTCUT_DEFINITIONS[item.actionId];
                const entry = editableShortcutSettingsEntry(item.actionId, group.label);
                const actionPreference = preferences.actions[definition.id];
                const platformOverrides = actionPreference?.platformOverrides ?? {};
                const missingPlatforms = SHORTCUT_PLATFORMS.filter(
                  (platform) => platformOverrides[platform.id] === undefined,
                );
                const enabled = isShortcutActionEnabled(definition.id);
                const saved =
                  platformOverrides[currentShortcutPlatform()] ?? actionPreference?.common;
                const unsupportedMenuKey =
                  enabled &&
                  pageContext.editableMenuShortcuts &&
                  saved?.some(({ code }) => !menuCanBind(definition.id, code));
                const rowClassName =
                  "border-b border-border/60 py-1.5 last:border-b-0 last:pb-0 @[40rem]/settings:py-1 @[40rem]/settings:last:pb-0";
                const rowContent = (
                  <>
                    <div className="flex flex-wrap items-center gap-2 phone:min-h-11 phone:gap-5">
                      <span className="min-w-32 flex-1">
                        <span className="block text-ui text-foreground">
                          {definition.id === "composer.sendWithQueue" && pageContext.alwaysSteer
                            ? "Queue message until the agent finishes"
                            : definition.label}
                        </span>
                        {definition.note ? (
                          <span className="block text-xs text-muted-foreground">
                            {definition.note}
                          </span>
                        ) : null}
                        {unsupportedMenuKey && (
                          <span className="block text-xs text-destructive">
                            The desktop menu cannot use this saved key. Record a different shortcut
                            or restore the default.
                          </span>
                        )}
                        {!actionPreference?.common && !platformOverrides.macos
                          ? macWindowsKeyPositionNotes(definition.id, defaultContext).map(
                              (note) => (
                                <span key={note} className="block text-xs text-muted-foreground">
                                  {note}
                                </span>
                              ),
                            )
                          : null}
                      </span>
                      <Switch
                        {...{ "data-settings-control": settingsControlId(entry, "enabled") }}
                        checked={enabled}
                        onCheckedChange={(checked) => setEnabled(definition.id, checked)}
                        aria-label={`${enabled ? "Disable" : "Enable"} ${definition.label} shortcut`}
                        className="scale-90 phone:after:min-h-[calc(44px/0.9)] phone:after:min-w-[calc(44px/0.9)]"
                      />
                      <ShortcutBindingButton
                        controlProps={{
                          "data-settings-control": settingsControlId(entry, "record"),
                        }}
                        label={definition.label}
                        platform={null}
                        bindings={actionPreference?.common ?? defaultsFor(definition.id)}
                        recording={
                          recording !== null &&
                          "actionId" in recording &&
                          recording.actionId === definition.id &&
                          recording.platform === null
                        }
                        onRecord={() => startRecording({ actionId: definition.id, platform: null })}
                      />
                      <TooltipProvider>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <span className="inline-flex">
                              <Button
                                type="button"
                                variant="ghost"
                                size="icon-sm"
                                {...{
                                  "data-settings-control": settingsControlId(entry, "restore"),
                                }}
                                aria-label={`Restore default shortcut for ${definition.label}`}
                                disabled={!isChanged(definition.id)}
                                onClick={() => {
                                  stopRecording();
                                  restore(definition.id);
                                }}
                              >
                                <RotateCcwIcon />
                              </Button>
                            </span>
                          </TooltipTrigger>
                          <TooltipContent>{`Restore default shortcut for ${definition.label}`}</TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                      <DropdownMenu>
                        <DropdownMenuTrigger asChild>
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-xs"
                            disabled={missingPlatforms.length === 0}
                            {...{ "data-settings-control": settingsControlId(entry, "add") }}
                            aria-label={`Add system override for ${definition.label}`}
                          >
                            <PlusIcon />
                          </Button>
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end" {...settingsOverlayProps(entry, "add")}>
                          <div data-settings-region={`${entry.id}:platforms`}>
                            {missingPlatforms.map((platform) => (
                              <DropdownMenuItem
                                key={platform.id}
                                data-settings-row-action={platform.id}
                                onSelect={(event) => {
                                  event.preventDefault();
                                  addPlatformOverride(definition.id, platform.id);
                                }}
                              >
                                {platform.label}
                              </DropdownMenuItem>
                            ))}
                          </div>
                        </DropdownMenuContent>
                      </DropdownMenu>
                    </div>
                    {SHORTCUT_PLATFORMS.filter(
                      (platform) => platformOverrides[platform.id] !== undefined,
                    ).map((platform) => (
                      <div
                        key={platform.id}
                        data-testid={`shortcut-platform-${definition.id}-${platform.id}`}
                        className="mt-1 ml-4 flex flex-wrap items-center gap-2 border-l border-border/60 pl-3 phone:mt-3 phone:min-h-11 phone:gap-5"
                      >
                        <span className="min-w-20 flex-1 text-sm text-muted-foreground">
                          {platform.label}
                        </span>
                        <ShortcutBindingButton
                          controlProps={{
                            "data-settings-control": settingsControlId(
                              entry,
                              `record-${platform.id}`,
                            ),
                          }}
                          label={definition.label}
                          platform={platform.id}
                          bindings={
                            platformOverrides[platform.id] ??
                            defaultsFor(definition.id, platform.id)
                          }
                          recording={
                            recording !== null &&
                            "actionId" in recording &&
                            recording.actionId === definition.id &&
                            recording.platform === platform.id
                          }
                          onRecord={() =>
                            startRecording({ actionId: definition.id, platform: platform.id })
                          }
                        />
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-xs"
                          {...{
                            "data-settings-control": settingsControlId(
                              entry,
                              `restore-${platform.id}`,
                            ),
                          }}
                          aria-label={`Restore ${platform.label} shortcut for ${definition.label}`}
                          onClick={() => restore(definition.id, platform.id)}
                        >
                          <RotateCcwIcon />
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-xs"
                          {...{
                            "data-settings-control": settingsControlId(
                              entry,
                              `delete-${platform.id}`,
                            ),
                          }}
                          aria-label={`Delete ${platform.label} override for ${definition.label}`}
                          onClick={() => restore(definition.id, platform.id, true)}
                        >
                          <Trash2Icon />
                        </Button>
                      </div>
                    ))}
                    {definition.id === "pollSessions" && (
                      <SessionNavigationSettings entry={entry} />
                    )}
                  </>
                );

                return (
                  <ShortcutSettingsRow
                    key={item.key}
                    entry={entry}
                    group={{ title: group.label }}
                    data-testid={`shortcut-editor-row-${definition.id}`}
                    className={rowClassName}
                  >
                    {rowContent}
                  </ShortcutSettingsRow>
                );
              })}
            </ul>
          </details>
        </SettingsItem>
      ))}
      {categoryId === "menus" && showTerminalGroup && (
        <SettingsItem entry={TERMINAL_SHORTCUTS_ENTRY}>
          <details
            open={isGroupOpen("terminal")}
            className="mb-2 rounded-xl border border-border bg-card px-3 py-2 last:mb-0"
          >
            <summary
              {...settingsControlProps(TERMINAL_SHORTCUTS_ENTRY, "disclosure")}
              className="cursor-pointer select-none text-ui font-medium"
              onClick={(event) => {
                event.preventDefault();
                toggleGroup("terminal");
              }}
            >
              {TERMINAL_GROUP_LABEL}
            </summary>
            <p className="mt-2 text-sm text-muted-foreground">
              Applies to hardware keys while the terminal has focus. Physical Cmd+C, Cmd+K and Cmd+R
              keep their usual behavior with By name. The browser or system can reserve shortcuts
              such as Cmd+N and Win combinations.
            </p>
            <label className="mt-2 flex flex-wrap items-center justify-between gap-2 text-ui">
              Client platform
              <select
                {...settingsControlProps(TERMINAL_SHORTCUTS_ENTRY, "platform")}
                className={TERMINAL_SELECT_CLASS}
                value={terminalPlatform}
                onChange={(event) => {
                  stopRecording();
                  setEditingCustomMap(false);
                  setError(null);
                  setTerminalPlatform(event.target.value as ShortcutPlatform);
                }}
              >
                {SHORTCUT_PLATFORMS.map(({ id, label }) => (
                  <option key={id} value={id}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            {matchesTerminalMap && (
              <div className="border-b border-border/60 py-2">
                <label className="flex flex-wrap items-center justify-between gap-2 text-ui">
                  {TERMINAL_MODIFIER_MAP_LABEL}
                  <select
                    {...settingsControlProps(TERMINAL_SHORTCUTS_ENTRY, "mapping")}
                    className={TERMINAL_SELECT_CLASS}
                    value={editingCustomMap ? "custom" : (terminalPreset ?? "custom")}
                    onChange={(event) => {
                      const preset = event.target.value as
                        keyof typeof TERMINAL_MODIFIER_PRESETS | "custom";
                      setEditingCustomMap(preset === "custom");
                      if (preset !== "custom") saveTerminalMap(TERMINAL_MODIFIER_PRESETS[preset]);
                    }}
                  >
                    <option value="byName">{TERMINAL_MODIFIER_PRESET_LABELS.byName}</option>
                    <option value="altAsCmd">{TERMINAL_MODIFIER_PRESET_LABELS.altAsCmd}</option>
                    <option value="swapAltCmd">{TERMINAL_MODIFIER_PRESET_LABELS.swapAltCmd}</option>
                    <option value="custom">{TERMINAL_MODIFIER_PRESET_LABELS.custom}</option>
                  </select>
                </label>
                {terminalMapHints.length > 0 && (
                  <p className="mt-1 text-xs text-muted-foreground">{terminalMapHints.join(" ")}</p>
                )}
                {(editingCustomMap || !terminalPreset) && (
                  <div className="mt-2 grid gap-2">
                    {TERMINAL_PHYSICAL_MODIFIERS.map(([physical, label]) => (
                      <label
                        className="flex flex-wrap items-center justify-between gap-2 text-ui"
                        key={physical}
                      >
                        {label}
                        <select
                          {...settingsControlProps(TERMINAL_SHORTCUTS_ENTRY, physical)}
                          className={TERMINAL_SELECT_CLASS}
                          value={terminalMap[physical]}
                          onChange={(event) =>
                            saveTerminalMap({
                              ...terminalMap,
                              [physical]: event.target.value as ModifierRole,
                            })
                          }
                        >
                          <option value="ctrl">Ctrl</option>
                          <option value="alt">Alt / Option</option>
                          <option value="cmd">Command</option>
                        </select>
                      </label>
                    ))}
                  </div>
                )}
              </div>
            )}
            {matchesPasteBox && (
              <div className="border-b border-border/60 py-2">
                <label className="flex flex-wrap items-center justify-between gap-2 text-ui">
                  {TERMINAL_PASTE_BOX_LABEL}
                  <select
                    {...settingsControlProps(TERMINAL_SHORTCUTS_ENTRY, "paste")}
                    aria-describedby={pasteBoxDescriptionId}
                    className={TERMINAL_SELECT_CLASS}
                    value={pasteBoxMode}
                    onChange={(event) => {
                      stopRecording();
                      saveTerminalChange({
                        platform: terminalPlatform,
                        field: "pasteBoxMode",
                        value: event.target.value as TerminalPasteBoxMode,
                      });
                    }}
                  >
                    {Object.entries(TERMINAL_PASTE_BOX_LABELS).map(([value, label]) => (
                      <option key={value} value={value}>
                        {label}
                      </option>
                    ))}
                  </select>
                </label>
                <p id={pasteBoxDescriptionId} className="mt-1 text-xs text-muted-foreground">
                  Choose when a terminal paste shortcut or button opens an editable text box.
                </p>
              </div>
            )}
            {terminalRows.length > 0 && (
              <ul className="mt-1">
                {terminalRows.map((id) => {
                  const { label } = TERMINAL_BINDINGS[id];
                  const entry = TERMINAL_BINDING_ENTRIES.find(
                    (candidate) => candidate.id === `terminal-binding.${id}`,
                  )!;
                  const binding = terminalPreferences.bindings?.[id];
                  const hasOverride = binding?.platformOverrides?.[terminalPlatform] !== undefined;
                  const bindings = terminalBindingsFor(terminalPreferences, id, terminalPlatform);
                  const physicalBindings = bindings.flatMap((chord) =>
                    remappedTerminalBindingLabels(chord, terminalMap, terminalPlatform),
                  );
                  return (
                    <li key={id} className="border-b border-border/60 py-1.5 last:border-b-0">
                      <SettingsItem
                        entry={entry}
                        className="flex flex-wrap items-center gap-2 phone:min-h-11"
                      >
                        <div className="min-w-32 flex-1 text-ui">
                          <span>{label}</span>
                          {physicalBindings.length > 0 && (
                            <p className="text-xs text-muted-foreground">
                              Press {physicalBindings.join(" or ")}
                            </p>
                          )}
                        </div>
                        <ShortcutBindingButton
                          controlProps={{
                            "data-settings-control": settingsControlId(entry, "record"),
                          }}
                          label={label}
                          platform={terminalPlatform}
                          bindings={bindings}
                          recording={
                            recording !== null &&
                            "terminalId" in recording &&
                            recording.terminalId === id &&
                            recording.platform === terminalPlatform
                          }
                          onRecord={() =>
                            startRecording({ terminalId: id, platform: terminalPlatform })
                          }
                          terminal
                        />
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-sm"
                          disabled={!hasOverride}
                          data-settings-control={settingsControlId(entry, "restore")}
                          aria-label={`Restore ${platformLabel(terminalPlatform)} shortcut for ${label}`}
                          onClick={() => {
                            stopRecording();
                            saveTerminalChange({
                              platform: terminalPlatform,
                              field: id,
                              value: null,
                            });
                          }}
                        >
                          <RotateCcwIcon />
                        </Button>
                      </SettingsItem>
                    </li>
                  );
                })}
              </ul>
            )}
          </details>
        </SettingsItem>
      )}
    </>
  );

  const selectCategory = (id: string) => {
    const params = new URLSearchParams(location.search);
    if (!location.hash && params.get("tab") === id) return;
    stopRecording();
    params.set("tab", id);
    navigate({ search: params.toString(), hash: "" }, { replace: true, state: location.state });
  };
  const hasMatches =
    visibleGroups.length > 0 || showTerminalGroup || mobileControlsMatch || showMacKeyPositions;
  return (
    <div className="min-w-0">
      {toolbar}
      <SettingsItem entry={SHORTCUT_CATEGORIES_ENTRY} className="min-w-0">
        <Tabs value={category} onValueChange={selectCategory} className="min-w-0">
          <span className="sr-only">{SHORTCUT_CATEGORIES_ENTRY.label}</span>
          <TabsList
            ref={tabListRef}
            {...settingsControlProps(SHORTCUT_CATEGORIES_ENTRY, "category")}
            tabIndex={0}
            hidden={forceOpen}
            className="h-auto! min-h-9 w-full min-w-0 max-w-full justify-start overflow-x-auto"
          >
            {SHORTCUT_CATEGORIES.map(({ id, label }) => {
              const count =
                id === "mobile"
                  ? MOBILE_KEY_SURFACES.reduce(
                      (total, surface) =>
                        total +
                        mobileKeys[surface].top.keys.length +
                        mobileKeys[surface].bottom.keys.length,
                      0,
                    )
                  : mergedGroups
                      .filter((group) => shortcutCategoryForGroup(group.id) === id)
                      .reduce((total, group) => total + group.items.length, 0) +
                    (id === "menus" ? TERMINAL_BINDING_IDS.length : 0);
              return (
                <TabsTrigger
                  key={id}
                  ref={category === id ? selectedTabRef : undefined}
                  value={id}
                  onClick={() => {
                    if (id === category) selectCategory(id);
                  }}
                  className="h-auto min-h-8 flex-none px-2.5 phone:min-h-11"
                >
                  {label}{" "}
                  <span className="font-normal tabular-nums text-muted-foreground">{count}</span>
                </TabsTrigger>
              );
            })}
          </TabsList>
          {forceOpen && (
            <h2 className="text-ui font-medium">{interfaceText("shortcutsAllResults")}</h2>
          )}
          {SHORTCUT_CATEGORIES.map(({ id }) => {
            const groups = visibleGroups.filter(
              (group) => shortcutCategoryForGroup(group.id) === id,
            );
            const hasContent =
              groups.length > 0 ||
              (id === "general" && showMacKeyPositions) ||
              (id === "menus" && showTerminalGroup) ||
              (id === "mobile" && mobileControlsMatch);
            const visible = forceOpen ? hasContent : category === id;
            return (
              <TabsContent
                key={id}
                value={id}
                forceMount
                hidden={!visible}
                tabIndex={-1}
                {...(forceOpen && {
                  role: undefined,
                  "aria-labelledby": undefined,
                })}
                className="min-w-0"
              >
                {renderCategory(id, groups)}
                {id === "mobile" && (
                  <div className="rounded-xl border border-border bg-card px-3 py-2">
                    <h2 className="text-ui font-medium">{mobileControlsLabel}</h2>
                    <p className="mt-1 text-sm text-muted-foreground">
                      {mobileControlsDescription}
                    </p>
                    <TerminalBarEditor
                      preferences={mobilePreferences}
                      visible={visible}
                      navigationKey={location.key}
                      matchingSurfaces={matchingMobileSurfaces}
                    />
                  </div>
                )}
              </TabsContent>
            );
          })}
          {forceOpen && !hasMatches && (
            <p role="status" className="py-6 text-center text-ui text-muted-foreground">
              {trimmedSearch ? `No shortcuts match “${trimmedSearch}”` : "No matching shortcuts."}
            </p>
          )}
        </Tabs>
      </SettingsItem>
      <span className="sr-only">
        Current platform: {platformLabel(currentShortcutPlatform())}. Effective shortcuts update
        immediately.
      </span>
    </div>
  );
}
