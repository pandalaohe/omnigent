import {
  DEFAULT_SHORTCUT_DEFINITIONS,
  SHORTCUT_ACTION_IDS,
  type ShortcutActionId,
  type ShortcutChord,
  type ShortcutPlatform,
  currentShortcutPlatform,
  eventMatchesShortcut,
  isShortcutActionEnabled,
  resolvedShortcutChords,
  shortcutAriaKeys,
  shortcutBindingLabels,
  shortcutChordIdentity,
} from "@/lib/keyboardShortcutPreferences";
import { snippetDisplayTitle } from "@/lib/promptSnippetMatch";
import {
  type PromptSnippet,
  hasRequiredSnippetModifier,
  readPromptSnippetPreferences,
} from "@/lib/promptSnippetPreferences";
import type { Chord } from "@/lib/shortcuts/chord";
import {
  APP_SHORTCUT_BINDINGS,
  type ShortcutEnvironment,
  type ShortcutId,
  WORKSPACE_SIDEBAR_BINDINGS,
} from "@/lib/shortcuts/registry";
import { ACTION_TO_SHORTCUT_ID } from "@/pages/settings/mergedShortcuts";

const ALL_SHORTCUT_PLATFORMS: readonly ShortcutPlatform[] = ["macos", "windows", "linux"];

export interface SnippetShortcutConflict {
  kind: "snippet" | "appAction" | "builtin";
  id: string;
  label: string;
}

const KEY_TO_CODE: Record<string, string> = {
  enter: "Enter",
  escape: "Escape",
  esc: "Escape",
  tab: "Tab",
  " ": "Space",
  space: "Space",
  backspace: "Backspace",
  arrowup: "ArrowUp",
  arrowdown: "ArrowDown",
  arrowleft: "ArrowLeft",
  arrowright: "ArrowRight",
  "/": "Slash",
  "`": "Backquote",
  "~": "Backquote",
  "[": "BracketLeft",
  "]": "BracketRight",
  ",": "Comma",
  ".": "Period",
  "\\": "Backslash",
  ";": "Semicolon",
  "'": "Quote",
  "-": "Minus",
  "=": "Equal",
};

const CONFIGURABLE_REGISTRY_IDS: ReadonlySet<ShortcutId> = new Set(
  Object.values(ACTION_TO_SHORTCUT_ID).filter((id): id is ShortcutId => id !== undefined),
);

function codeFromRegistryKey(key: string): string | null {
  if (/^[a-z]$/i.test(key)) return `Key${key.toUpperCase()}`;
  if (/^[0-9]$/.test(key)) return `Digit${key}`;
  return KEY_TO_CODE[key.toLowerCase()] ?? null;
}

function registryChordIdentities(chord: Chord, platform: ShortcutPlatform): string[] {
  const code = chord.code ?? (chord.key ? codeFromRegistryKey(chord.key) : null);
  if (!code) return [];
  const alt = Boolean(chord.alt);
  const shift = Boolean(chord.shift);
  if (chord.eitherCommandKey && chord.mod) {
    return [
      `${!chord.ctrl ? "" : "C"}M${alt ? "A" : ""}${shift ? "S" : ""}:${code}`,
      `C${alt ? "A" : ""}${shift ? "S" : ""}:${code}`,
    ];
  }
  const meta = Boolean(chord.mod) && platform === "macos";
  const ctrl = Boolean(chord.ctrl) || (Boolean(chord.mod) && platform !== "macos");
  return [`${ctrl ? "C" : ""}${meta ? "M" : ""}${alt ? "A" : ""}${shift ? "S" : ""}:${code}`];
}

function environmentVariants(platform: ShortcutPlatform): ShortcutEnvironment[] {
  const mac = platform === "macos";
  return [
    { mac, native: false, desktopMenu: false, goMenu: false, submitWithModEnter: true },
    { mac, native: false, desktopMenu: false, goMenu: false, submitWithModEnter: false },
    { mac, native: true, desktopMenu: true, goMenu: true, submitWithModEnter: true },
    { mac, native: true, desktopMenu: true, goMenu: true, submitWithModEnter: false },
  ];
}

export function isValidSnippetShortcut(
  chord: ShortcutChord,
): { ok: true } | { ok: false; reason: string } {
  if (!hasRequiredSnippetModifier(chord)) {
    return { ok: false, reason: "Include Ctrl, Alt, or Command in a prompt shortcut." };
  }
  return { ok: true };
}

function chordIdentitiesMatch(first: string, second: string): boolean {
  if (first === second) return true;
  const firstSep = first.indexOf(":");
  const secondSep = second.indexOf(":");
  if (firstSep === -1 || secondSep === -1) return false;
  if (first.slice(0, firstSep) !== second.slice(0, secondSep)) return false;
  const firstCode = first.slice(firstSep + 1);
  const secondCode = second.slice(secondSep + 1);
  return (
    (firstCode === "Digit*" && /^Digit[0-9]$/.test(secondCode)) ||
    (secondCode === "Digit*" && /^Digit[0-9]$/.test(firstCode))
  );
}

function resolvedToShortcutChords(
  actionId: ShortcutActionId,
  platform: ShortcutPlatform,
): ShortcutChord[] {
  return resolvedShortcutChords(actionId, platform).flatMap((resolved) => {
    const modifiers: ShortcutChord["modifiers"] = [];
    if (resolved.ctrl) modifiers.push("control");
    if (resolved.meta) modifiers.push("meta");
    if (resolved.alt) modifiers.push("alt");
    if (resolved.shift) modifiers.push("shift");
    const base: ShortcutChord = { code: resolved.code, modifiers };
    if (actionId === "recentSessions" && !modifiers.includes("shift")) {
      return [base, { code: resolved.code, modifiers: [...modifiers, "shift"] }];
    }
    return [base];
  });
}

function expandAppBindings(
  actionId: ShortcutActionId,
  bindings: readonly ShortcutChord[],
): ShortcutChord[] {
  if (actionId !== "recentSessions") return [...bindings];
  return bindings.flatMap((binding) =>
    binding.modifiers.includes("shift")
      ? [binding]
      : [binding, { code: binding.code, modifiers: [...binding.modifiers, "shift"] }],
  );
}

function composerHistoryChords(platform: ShortcutPlatform): ShortcutChord[] {
  if (platform === "macos") {
    return [
      { code: "KeyZ", modifiers: ["control"] },
      { code: "KeyZ", modifiers: ["meta"] },
      { code: "KeyZ", modifiers: ["meta", "shift"] },
    ];
  }
  return [
    { code: "KeyZ", modifiers: ["control"] },
    { code: "KeyZ", modifiers: ["control", "shift"] },
    { code: "KeyY", modifiers: ["control"] },
  ];
}

export function findSnippetShortcutConflicts(
  chord: ShortcutChord,
  options: {
    excludeSnippetId?: string;
    snippets?: readonly PromptSnippet[];
    platform?: ShortcutPlatform;
  } = {},
): SnippetShortcutConflict[] {
  const platforms = options.platform ? [options.platform] : ALL_SHORTCUT_PLATFORMS;
  const snippets = options.snippets ?? readPromptSnippetPreferences().snippets;
  const conflicts: SnippetShortcutConflict[] = [];
  const seen = new Set<string>();

  for (const platform of platforms) {
    const targetIdentity = shortcutChordIdentity(chord, platform);

    for (const candidate of snippets) {
      if (candidate.id === options.excludeSnippetId || !candidate.shortcut) continue;
      const candidateIdentity = shortcutChordIdentity(candidate.shortcut, platform);
      if (chordIdentitiesMatch(candidateIdentity, targetIdentity)) {
        const key = `snippet:${candidate.id}`;
        if (!seen.has(key)) {
          seen.add(key);
          conflicts.push({
            kind: "snippet",
            id: candidate.id,
            label: `Saved prompt: ${snippetDisplayTitle(candidate)}`,
          });
        }
      }
    }

    for (const actionId of SHORTCUT_ACTION_IDS) {
      if (!isShortcutActionEnabled(actionId)) continue;
      const matched = resolvedToShortcutChords(actionId, platform).some((candidateChord) =>
        chordIdentitiesMatch(shortcutChordIdentity(candidateChord, platform), targetIdentity),
      );
      if (matched) {
        const key = `appAction:${actionId}`;
        if (!seen.has(key)) {
          seen.add(key);
          conflicts.push({
            kind: "appAction",
            id: actionId,
            label: DEFAULT_SHORTCUT_DEFINITIONS[actionId].label,
          });
        }
      }
    }

    const envs = environmentVariants(platform);
    for (const binding of [...APP_SHORTCUT_BINDINGS, ...WORKSPACE_SIDEBAR_BINDINGS]) {
      if (binding.group === "slash") continue;
      const configurable = CONFIGURABLE_REGISTRY_IDS.has(binding.id);
      const matched = envs.some((env) => {
        const chords = configurable
          ? (binding.menuChords?.(env) ?? [])
          : [
              ...binding.chords(env),
              ...(binding.secondaryChords?.(env) ?? []),
              ...(binding.menuChords?.(env) ?? []),
            ];
        return chords.some((entry) =>
          registryChordIdentities(entry, platform).some((registryIdentity) =>
            chordIdentitiesMatch(registryIdentity, targetIdentity),
          ),
        );
      });
      if (matched) {
        const key = `builtin:${binding.id}`;
        if (!seen.has(key)) {
          seen.add(key);
          conflicts.push({
            kind: "builtin",
            id: binding.id,
            label: binding.label,
          });
        }
      }
    }

    if (
      composerHistoryChords(platform).some((historyChord) =>
        chordIdentitiesMatch(shortcutChordIdentity(historyChord, platform), targetIdentity),
      )
    ) {
      const key = "builtin:composer-history";
      if (!seen.has(key)) {
        seen.add(key);
        conflicts.push({
          kind: "builtin",
          id: "composer-history",
          label: "Undo / Redo",
        });
      }
    }
  }

  return conflicts;
}

export function findSnippetConflictsForAppShortcut(
  actionId: ShortcutActionId,
  bindings: readonly ShortcutChord[],
  platform = currentShortcutPlatform(),
  snippets = readPromptSnippetPreferences().snippets,
): PromptSnippet[] {
  const expanded = expandAppBindings(actionId, bindings);
  if (expanded.length === 0 || snippets.length === 0) return [];
  const identities = expanded.map((binding) => shortcutChordIdentity(binding, platform));
  return snippets.filter((snippet) => {
    if (snippet.shortcut == null) return false;
    const snippetIdentity = shortcutChordIdentity(snippet.shortcut, platform);
    return identities.some((identity) => chordIdentitiesMatch(identity, snippetIdentity));
  });
}

export function findMatchingPromptSnippet(
  event: Pick<KeyboardEvent, "code" | "key" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">,
  snippets: readonly PromptSnippet[],
  platform = currentShortcutPlatform(),
): PromptSnippet | null {
  for (const snippet of snippets) {
    if (!snippet.shortcut) continue;
    if (eventMatchesShortcut(event, snippet.shortcut, platform)) {
      return snippet;
    }
  }
  return null;
}

export function formatSnippetShortcutKeys(
  chord: ShortcutChord,
  platform = currentShortcutPlatform(),
): string[] {
  return shortcutBindingLabels(chord, platform);
}

export function snippetShortcutAriaKeys(
  chord: ShortcutChord,
  platform = currentShortcutPlatform(),
): string {
  return shortcutAriaKeys(chord, platform);
}
