import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Fragment, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { PlusIcon, RotateCcwIcon, SearchIcon, Trash2Icon } from "lucide-react";

import { Kbd, useKeyboardShortcutsVersion } from "@/components/KeyboardShortcut";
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
import { SettingRow } from "@/components/SettingsFields";
import { SessionNavigationSettings } from "@/components/SessionNavigationSettings";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { useMobileAssistantPreferences } from "@/lib/mobileAssistantPreferences";
import { useLocation } from "@/lib/routing";
import { currentShortcutEnvironment } from "@/lib/shortcuts/registry";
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
  defaultShortcutBindings,
  deleteShortcutPlatformOverride,
  eventMatchesShortcut,
  findShortcutConflicts,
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
import { SHORTCUTS_SEARCH_ENTRY } from "@/pages/settings/search/catalog/shortcuts";
import { parseChordQuery } from "@/pages/settings/search/chordQuery";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import { parseSettingsHash, settingsControlProps } from "@/pages/settings/search/settingsControl";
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
}: {
  label: string;
  platform: ShortcutPlatform | null;
  bindings: ShortcutChord[];
  recording: boolean;
  onRecord: () => void;
  terminal?: boolean;
}) {
  const displayPlatform = platform ?? currentShortcutPlatform();
  const targetLabel = platform
    ? `${SHORTCUT_PLATFORMS.find((entry) => entry.id === platform)?.label} shortcut`
    : "common shortcut";
  return (
    <button
      type="button"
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
  useMobileAssistantPreferences();
  const terminalPreferences = readTerminalKeyboardPreferences();
  const [terminalPlatform, setTerminalPlatform] = useState(currentShortcutPlatform);
  const pasteBoxDescriptionId = useId();
  const [editingCustomMap, setEditingCustomMap] = useState(false);
  const [recording, setRecording] = useState<RecordingTarget | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [changedOnly, setChangedOnly] = useState(false);

  const pageContext = useShortcutPageContext();
  const pageGroups = useShortcutPageGroups();
  const mergedGroups = useMemo(() => buildMergedShortcutGroups(pageGroups), [pageGroups]);

  const [userOpenGroups, setUserOpenGroups] = useState<Record<string, boolean>>({});
  const [searchFoldState, setSearchFoldState] = useState<{
    filterKey: string;
    folded: ReadonlySet<string>;
  }>({ filterKey: "", folded: EMPTY_FOLDED_GROUPS });

  // A link to one shortcut, such as a Settings search result, clears filters on navigation and opens its group.
  const location = useLocation();
  const revealedLocationRef = useRef<{ location: typeof location; opened: boolean } | null>(null);
  useLayoutEffect(() => {
    const target = parseSettingsHash(location.hash);
    if (!target) {
      revealedLocationRef.current = null;
      return;
    }
    const isNewNavigation = revealedLocationRef.current?.location !== location;
    if (isNewNavigation) {
      setSearch("");
      setChangedOnly(false);
      revealedLocationRef.current = { location, opened: false };
    }
    if (revealedLocationRef.current && !revealedLocationRef.current.opened) {
      const groupId = findGroupIdForSettingsItem(mergedGroups, target.id);
      if (groupId) {
        revealedLocationRef.current.opened = true;
        setUserOpenGroups((previous) =>
          previous[groupId] === true ? previous : { ...previous, [groupId]: true },
        );
      }
    }
  }, [location, mergedGroups]);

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
  const defaultContext = useMemo(
    () => ({
      submitWithModEnter: pageContext.submitWithModEnter,
      nativeShell: pageContext.native,
    }),
    [pageContext.submitWithModEnter, pageContext.native],
  );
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
  const filterKey = `${trimmedSearch}\u0000${changedOnly ? "1" : "0"}`;
  const activeSearchFolded =
    searchFoldState.filterKey === filterKey ? searchFoldState.folded : EMPTY_FOLDED_GROUPS;

  const isGroupOpen = (groupId: string) =>
    forceOpen
      ? !activeSearchFolded.has(groupId)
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
      setSearchFoldState((previous) => {
        const currentFolded =
          previous.filterKey === filterKey ? previous.folded : EMPTY_FOLDED_GROUPS;
        const nextFolded = new Set(currentFolded);
        if (nextOpen) nextFolded.delete(groupId);
        else nextFolded.add(groupId);
        return { filterKey, folded: nextFolded };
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
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.repeat || event.isComposing) return;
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
      const recordedChord = shortcutChordFromEvent(event);
      if (!recordedChord) return;
      const normalizedChord = normalizeRecordedPrimary(recordedChord);
      if (recording.actionId === "pinnedSession" && !/^Digit[0-9]$/.test(recordedChord.code)) {
        event.preventDefault();
        event.stopPropagation();
        setError("Jump to pinned session must use a number key from 1 to 0.");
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
      const chord =
        recording.actionId === "pinnedSession" && /^Digit[0-9]$/.test(recordedChord.code)
          ? { ...normalizedChord, code: "Digit*" }
          : normalizedChord;
      event.preventDefault();
      event.stopPropagation();

      const platforms = recording.platform
        ? [recording.platform]
        : (["macos", "windows", "linux"] as ShortcutPlatform[]);
      const conflicts = new Set<ShortcutActionId>();
      for (const platform of platforms) {
        for (const conflict of findShortcutConflicts(
          recording.actionId,
          [chord],
          platform,
          defaultContext,
        )) {
          conflicts.add(conflict);
        }
      }
      if (conflicts.size > 0) {
        const labels = [...conflicts].map(
          (actionId) => DEFAULT_SHORTCUT_DEFINITIONS[actionId].label,
        );
        setError(`That shortcut is already used by ${labels.join(", ")}.`);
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

  const resetPlatform = (actionId: ShortcutActionId, platform: ShortcutPlatform) => {
    const current = readKeyboardShortcutPreferences().actions[actionId] ?? {};
    writeShortcutPreference(actionId, {
      ...current,
      platformOverrides: {
        ...current.platformOverrides,
        [platform]: defaultsFor(actionId, platform),
      },
    });
    setError(null);
  };

  const setEnabled = (actionId: ShortcutActionId, enabled: boolean) => {
    const current = readKeyboardShortcutPreferences().actions[actionId] ?? {};
    const { enabled: _removed, ...rest } = current;
    writeShortcutPreference(actionId, enabled ? rest : { ...rest, enabled: false });
  };

  return (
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
                setSearch(event.target.value);
              }}
              onKeyDown={(event) => {
                // An IME's Escape cancels its composition, not the committed query.
                if (event.key === "Escape" && search !== "" && !isImeCompositionKeyEvent(event)) {
                  event.preventDefault();
                  stopRecording();
                  setSearch("");
                }
              }}
              {...settingsControlProps(SHORTCUTS_SEARCH_ENTRY, "search")}
              placeholder="Search shortcuts by name or keys"
              data-testid="shortcuts-search"
              className="min-w-0 flex-1 bg-transparent text-ui outline-none placeholder:text-muted-foreground/50"
            />
          </div>
        </SettingsItem>
        <label className="flex shrink-0 items-center gap-2 text-ui">
          <Switch
            aria-label="Changed only"
            checked={changedOnly}
            onCheckedChange={(value) => {
              stopRecording();
              setChangedOnly(value);
            }}
          />
          Changed only
        </label>
      </div>
      <p className="mb-4 text-sm text-muted-foreground">Click a shortcut to record.</p>
      {error ? (
        <p
          role="alert"
          className="mb-3 rounded-md bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          {error}
        </p>
      ) : null}
      {currentShortcutPlatform() === "macos" ? (
        <div className="mb-4 rounded-xl border border-border bg-card px-3 py-2">
          <SettingRow
            label="Use Windows key positions"
            hint="Default shortcuts use ⌘ where Windows uses Alt, and ⌃ where Windows uses Ctrl. Shortcuts you record yourself stay as recorded."
          >
            <Switch
              checked={readMacWindowsKeyPositions()}
              onCheckedChange={(checked) => writeMacWindowsKeyPositions(checked)}
              aria-label="Use Windows key positions"
            />
          </SettingRow>
        </div>
      ) : null}
      {visibleGroups.map((group) => (
        <details
          key={group.id}
          open={isGroupOpen(group.id)}
          className="mb-2 rounded-xl border border-border bg-card px-3 py-2 last:mb-0"
        >
          <summary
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
                    className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 py-2 last:border-b-0 last:pb-0"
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
              const actionPreference = preferences.actions[definition.id];
              const platformOverrides = actionPreference?.platformOverrides ?? {};
              const missingPlatforms = SHORTCUT_PLATFORMS.filter(
                (platform) => platformOverrides[platform.id] === undefined,
              );
              const enabled = isShortcutActionEnabled(definition.id);
              const rowClassName = "border-b border-border/60 py-1.5 last:border-b-0 last:pb-0";
              const rowContent = (
                <>
                  <div className="flex flex-wrap items-center gap-2 phone:min-h-11 phone:gap-5">
                    <span className="min-w-32 flex-1">
                      <span className="block text-ui text-foreground">{definition.label}</span>
                      {definition.note ? (
                        <span className="block text-xs text-muted-foreground">
                          {definition.note}
                        </span>
                      ) : null}
                      {!actionPreference?.common && !platformOverrides.macos
                        ? macWindowsKeyPositionNotes(definition.id, defaultContext).map((note) => (
                            <span key={note} className="block text-xs text-muted-foreground">
                              {note}
                            </span>
                          ))
                        : null}
                    </span>
                    <Switch
                      checked={enabled}
                      onCheckedChange={(checked) => setEnabled(definition.id, checked)}
                      aria-label={`${enabled ? "Disable" : "Enable"} ${definition.label} shortcut`}
                      className="scale-90 phone:after:min-h-[calc(44px/0.9)] phone:after:min-w-[calc(44px/0.9)]"
                    />
                    <ShortcutBindingButton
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
                              aria-label={`Restore default shortcut for ${definition.label}`}
                              disabled={!isChanged(definition.id)}
                              onClick={() => {
                                stopRecording();
                                resetShortcutPreference(definition.id);
                                setError(null);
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
                          aria-label={`Add system override for ${definition.label}`}
                        >
                          <PlusIcon />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        {missingPlatforms.map((platform) => (
                          <DropdownMenuItem
                            key={platform.id}
                            onSelect={(event) => {
                              event.preventDefault();
                              addPlatformOverride(definition.id, platform.id);
                            }}
                          >
                            {platform.label}
                          </DropdownMenuItem>
                        ))}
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
                        label={definition.label}
                        platform={platform.id}
                        bindings={
                          platformOverrides[platform.id] ?? defaultsFor(definition.id, platform.id)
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
                        aria-label={`Restore ${platform.label} shortcut for ${definition.label}`}
                        onClick={() => resetPlatform(definition.id, platform.id)}
                      >
                        <RotateCcwIcon />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label={`Delete ${platform.label} override for ${definition.label}`}
                        onClick={() => deleteShortcutPlatformOverride(definition.id, platform.id)}
                      >
                        <Trash2Icon />
                      </Button>
                    </div>
                  ))}
                  {definition.id === "pollSessions" && <SessionNavigationSettings />}
                </>
              );

              return item.anchorRow ? (
                <ShortcutSettingsRow
                  key={item.key}
                  row={item.anchorRow}
                  group={{ title: group.label }}
                  data-testid={`shortcut-editor-row-${definition.id}`}
                  className={rowClassName}
                >
                  {rowContent}
                </ShortcutSettingsRow>
              ) : (
                <li
                  key={item.key}
                  data-testid={`shortcut-editor-row-${definition.id}`}
                  className={rowClassName}
                >
                  {rowContent}
                </li>
              );
            })}
          </ul>
        </details>
      ))}
      {showTerminalGroup && (
        <details
          open={isGroupOpen("terminal")}
          className="mb-2 rounded-xl border border-border bg-card px-3 py-2 last:mb-0"
        >
          <summary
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
            keep their usual behavior with By name. The browser or system can reserve shortcuts such
            as Cmd+N and Win combinations.
          </p>
          <label className="mt-2 flex flex-wrap items-center justify-between gap-2 text-ui">
            Client platform
            <select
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
                const binding = terminalPreferences.bindings?.[id];
                const hasOverride = binding?.platformOverrides?.[terminalPlatform] !== undefined;
                const bindings = terminalBindingsFor(terminalPreferences, id, terminalPlatform);
                const physicalBindings = bindings.flatMap((chord) =>
                  remappedTerminalBindingLabels(chord, terminalMap, terminalPlatform),
                );
                return (
                  <li
                    key={id}
                    className="flex flex-wrap items-center gap-2 border-b border-border/60 py-1.5 last:border-b-0 phone:min-h-11"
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
                  </li>
                );
              })}
            </ul>
          )}
        </details>
      )}
      {visibleGroups.length === 0 && !showTerminalGroup && (
        <p role="status" className="py-6 text-center text-ui text-muted-foreground">
          {trimmedSearch ? `No shortcuts match “${trimmedSearch}”` : "No matching shortcuts."}
        </p>
      )}
      <span className="sr-only">
        Current platform: {platformLabel(currentShortcutPlatform())}. Effective shortcuts update
        immediately.
      </span>
    </div>
  );
}
