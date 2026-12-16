// Live matching and display for the shortcuts declared in registryDefinitions.
import {
  currentShortcutPlatform,
  fixedEditorShortcut,
  isShortcutRecordingActive,
  macWindowsDefaultChord,
  readKeyboardShortcutPreferences,
  shortcutChordFromEvent,
  type ShortcutPlatform,
} from "@/lib/keyboardShortcutPreferences";
import { supportsEditableMenuShortcuts } from "@/lib/nativeBridge";
import {
  chordAriaShortcut,
  chordKeyLabel,
  chordKeys,
  chordMatches,
  type Chord,
  type KeyChordInput,
} from "./chord";
import {
  currentShortcutEnvironment,
  SESSION_NUMBER_DIGITS,
  shortcutBinding,
  type ShortcutEnvironment,
  type ShortcutId,
  type ShortcutPageContext,
} from "./registryDefinitions";
import {
  isRegistryPreferenceActionId,
  preferenceChordToRegistryChord,
  registryChordToPreferenceChord,
  registryPreferenceAction,
} from "./registryPreferences";

export * from "./registryDefinitions";
export { registryPreferenceAction } from "./registryPreferences";

function platformFor(mac: boolean): ShortcutPlatform {
  if (mac) return "macos";
  const platform = currentShortcutPlatform();
  return platform === "macos" ? "windows" : platform;
}

/** A null result keeps the upstream matcher, including layout-aware and secondary chords. */
function changedChords(
  id: ShortcutId,
  environment: ShortcutEnvironment,
  defaults: Chord[],
): Chord[] | null {
  const action = registryPreferenceAction(id);
  if (!action) return null;
  // The classic workspace tabs use unmodified digits while their strip has focus.
  if (id === "workspace.tab") return null;
  const platform = platformFor(environment.mac);
  const preferences = readKeyboardShortcutPreferences();
  const preference = preferences.actions[action];
  if (preference?.enabled === false) return [];
  const bindings = preference?.platformOverrides?.[platform] ?? preference?.common;
  if (!bindings) {
    if (
      !environment.mac ||
      !preferences.macWindowsKeyPositions ||
      !isRegistryPreferenceActionId(action)
    )
      return null;
    return defaults.map((chord) => {
      const original = registryChordToPreferenceChord(chord);
      const mapped = macWindowsDefaultChord(original);
      if (mapped === original) return chord;
      // Keep key vs code, layout, and AltGraph policies from the original binding.
      return {
        ...chord,
        mod: false,
        ctrl: mapped.modifiers.includes("control"),
        alt: mapped.modifiers.includes("alt"),
        meta: mapped.modifiers.includes("meta"),
      };
    });
  }
  return bindings.flatMap((binding) =>
    binding.code === "Digit*"
      ? SESSION_NUMBER_DIGITS.map((digit) =>
          preferenceChordToRegistryChord({ ...binding, code: `Digit${digit}` }),
        )
      : [preferenceChordToRegistryChord(binding)],
  );
}

function canHavePageChord(id: ShortcutId, original: readonly Chord[]): boolean {
  return (
    original.length > 0 ||
    shortcutBinding(id).group === "files" ||
    id === "workspace.previousTab" ||
    id === "workspace.nextTab"
  );
}

/** Every chord that runs `id` now, the shown ones first, for matching and conflict checks. */
export function activeShortcutChords(
  id: ShortcutId,
  environment?: Partial<ShortcutEnvironment>,
): Chord[] {
  const resolved = currentShortcutEnvironment(environment);
  const binding = shortcutBinding(id);
  const original = binding.chords(resolved);
  if (!canHavePageChord(id, original)) return [];
  const defaults = [...original, ...(binding.secondaryChords?.(resolved) ?? [])];
  return changedChords(id, resolved, defaults) ?? defaults;
}

/** The chords `id` shows now, never a secondary one. */
export function primaryShortcutChords(
  id: ShortcutId,
  environment?: Partial<ShortcutEnvironment>,
): Chord[] {
  const resolved = currentShortcutEnvironment(environment);
  const original = shortcutBinding(id).chords(resolved);
  return canHavePageChord(id, original) ? (changedChords(id, resolved, original) ?? original) : [];
}

/** The index of the first of `id`'s active chords that `input` presses, or -1. */
export function matchedShortcutChordIndex(
  input: KeyChordInput | globalThis.KeyboardEvent,
  id: ShortcutId,
  environment?: Partial<ShortcutEnvironment>,
): number {
  if (
    isShortcutRecordingActive() ||
    input.isComposing ||
    input.keyCode === 229 ||
    input.key === "Process"
  )
    return -1;
  const resolved = currentShortcutEnvironment(environment);
  const chords = activeShortcutChords(id, resolved);
  return chords.findIndex((chord) => {
    if (chord.recorded && shortcutBinding(id).group === "files") {
      // A saved physical key can become Save or Tab after a layout or account change.
      const pressed = shortcutChordFromEvent({
        key: input.key,
        code: input.code ?? "",
        ctrlKey: input.ctrlKey,
        metaKey: input.metaKey,
        altKey: input.altKey,
        shiftKey: input.shiftKey,
      });
      if (pressed && fixedEditorShortcut(pressed, platformFor(resolved.mac), input.key))
        return false;
    }
    if (input.code || (!chord.recorded && !("getModifierState" in input))) {
      return chordMatches(chord, input, resolved.mac);
    }
    const code = shortcutChordFromEvent({
      key: input.key,
      code: "",
      ctrlKey: input.ctrlKey,
      metaKey: input.metaKey,
      altKey: input.altKey,
      shiftKey: input.shiftKey,
    })?.code;
    const altGraph =
      "getModifierState" in input ? input.getModifierState("AltGraph") : input.altGraph;
    return chordMatches(
      chord,
      {
        key: input.key,
        code,
        altGraph,
        ctrlKey: input.ctrlKey,
        metaKey: input.metaKey,
        altKey: input.altKey,
        shiftKey: input.shiftKey,
      },
      resolved.mac,
    );
  });
}

/** True when `input` presses one of `id`'s active chords. */
export function matchesShortcut(
  input: KeyChordInput | globalThis.KeyboardEvent,
  id: ShortcutId,
  environment?: Partial<ShortcutEnvironment>,
): boolean {
  return matchedShortcutChordIndex(input, id, environment) !== -1;
}

/** Key caps for the first of `id`'s chords here, or none when it has no chord. */
export function shortcutKeys(id: ShortcutId, environment?: Partial<ShortcutEnvironment>): string[] {
  const resolved = currentShortcutEnvironment(environment);
  const chord = primaryShortcutChords(id, resolved)[0];
  return chord ? chordKeys(chord, resolved.mac) : [];
}

/** The page row that lists binding `id`: its own, or the row it's an alternative on or part of. */
export function shortcutDisplayRow(id: ShortcutId): ShortcutId {
  const { alternateOf, partOf } = shortcutBinding(id);
  return (alternateOf ?? partOf ?? id) as ShortcutId;
}

/** The desktop menu's accelerators for `id` here, which the page never matches. */
export function menuShortcutChords(
  id: ShortcutId,
  environment?: Partial<ShortcutEnvironment>,
): Chord[] {
  const resolved = currentShortcutEnvironment(environment);
  const original = shortcutBinding(id).menuChords?.(resolved) ?? [];
  if (!original.length || !supportsEditableMenuShortcuts()) return original;
  return changedChords(id, resolved, original) ?? original;
}

/** Key caps for the chord `id` shows here: its own first chord, else the desktop menu's. */
export function shortcutShownKeys(id: ShortcutId, environment: ShortcutEnvironment): string[] {
  const chord = primaryShortcutChords(id, environment)[0] ?? menuShortcutChords(id, environment)[0];
  return chord ? chordKeys(chord, environment.mac) : [];
}

/** The keys `id`'s Keyboard shortcuts page row shows here. */
export function shortcutRowKeys(
  id: ShortcutId,
  environment: ShortcutEnvironment,
  context: ShortcutPageContext,
): string[] {
  const keys = shortcutShownKeys(id, environment);
  const rowKeys = shortcutBinding(id).rowKeys;
  return rowKeys ? rowKeys(keys, { context, environment }) : keys;
}

const CODE_MIRROR_KEY_NAMES: Record<string, string> = {
  Escape: "Escape",
  Enter: "Enter",
  Tab: "Tab",
};

/** The chord as a CodeMirror key name, such as `Mod-Alt-f`, for an editor keymap. */
export function codeMirrorKey(chord: Chord): string {
  const parts: string[] = [];
  if (chord.mod) parts.push("Mod");
  if (chord.ctrl) parts.push("Ctrl");
  if (chord.meta) parts.push("Meta");
  if (chord.alt) parts.push("Alt");
  if (chord.shift) parts.push("Shift");
  // A named key keeps its case, as CodeMirror's names need; a character is lowercased.
  const key =
    chord.code !== undefined ? chordKeyLabel({ ...chord, recorded: false }) : (chord.key ?? "");
  parts.push(CODE_MIRROR_KEY_NAMES[key] ?? (key.length === 1 ? key.toLowerCase() : key));
  return parts.join("-");
}

/** `id`'s active chords as CodeMirror key names, for an editor keymap. */
export function codeMirrorKeys(
  id: ShortcutId,
  environment?: Partial<ShortcutEnvironment>,
): string[] {
  return activeShortcutChords(id, environment).map(codeMirrorKey);
}

/** `aria-keyshortcuts` for the first of `id`'s chords here, or none when it has no chord. */
export function shortcutAriaKeys(
  id: ShortcutId,
  environment?: Partial<ShortcutEnvironment>,
): string | undefined {
  const resolved = currentShortcutEnvironment(environment);
  const chord = primaryShortcutChords(id, resolved)[0];
  return chord ? chordAriaShortcut(chord, resolved.mac) : undefined;
}
