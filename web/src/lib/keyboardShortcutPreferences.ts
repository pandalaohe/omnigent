import { queueUserPreferencePatch } from "./userPreferencesSync";
import { isNativeShell } from "./nativeBridge";
import { letterFromPhysicalCode } from "./keySequence";
import { shortcutBinding, type ShortcutEditorContext } from "./shortcuts/registryDefinitions";
import {
  isRegistryPreferenceActionId,
  REGISTRY_PREFERENCE_ACTIONS,
  registryDefaultConflictChords,
  registryDefaultShortcutBindings,
  registryPreferenceAvailable,
  registryPreferenceGroup,
  registryPreferenceLabel,
  registryPreferenceScope,
  type RegistryPreferenceActionId,
} from "./shortcuts/registryPreferences";

export type ShortcutPlatform = "macos" | "windows" | "linux";
export type ShortcutModifier = "primary" | "control" | "meta" | "alt" | "shift";

export interface ShortcutChord {
  code: string;
  modifiers: ShortcutModifier[];
}

export type ModifierRole = "ctrl" | "alt" | "cmd";
export type ModifierMap = Record<"ctrl" | "alt" | "meta", ModifierRole>;

export const TERMINAL_MODIFIER_PRESETS = {
  byName: { ctrl: "ctrl", alt: "alt", meta: "cmd" },
  altAsCmd: { ctrl: "ctrl", alt: "cmd", meta: "cmd" },
  swapAltCmd: { ctrl: "ctrl", alt: "cmd", meta: "alt" },
} as const satisfies Record<string, ModifierMap>;

export function terminalModifierPreset(map: ModifierMap) {
  return Object.entries(TERMINAL_MODIFIER_PRESETS).find(
    ([, preset]) => preset.ctrl === map.ctrl && preset.alt === map.alt && preset.meta === map.meta,
  )?.[0] as keyof typeof TERMINAL_MODIFIER_PRESETS | undefined;
}

interface LogicalKeyEvent {
  key: string;
  code: string;
  ctrl: boolean;
  alt: boolean;
  shift: boolean;
  cmd: boolean;
  remapped: boolean;
}

const US_PUNCTUATION: Record<string, string> = {
  Minus: "-_",
  Equal: "=+",
  BracketLeft: "[{",
  BracketRight: "]}",
  Backslash: "\\|",
  Semicolon: ";:",
  Quote: "'\"",
  Comma: ",<",
  Period: ".>",
  Slash: "/?",
  Backquote: "`~",
  Space: "  ",
};

function keyWithoutOption(event: KeyboardEvent): string {
  const position = Number(event.shiftKey);
  if (/^Digit[0-9]$/.test(event.code)) {
    const digit = Number(event.code.slice(-1));
    return event.shiftKey ? ")!@#$%^&*("[digit] : String(digit);
  }
  const letter = /^Key[A-Z]$/.test(event.code) && letterFromPhysicalCode(event.code);
  if (letter) return event.shiftKey ? letter.toUpperCase() : letter;
  return US_PUNCTUATION[event.code]?.[position] ?? event.key;
}

export function logicalKeyEvent(
  event: KeyboardEvent,
  map: ModifierMap,
  platform: ShortcutPlatform,
): LogicalKeyEvent | { passthrough: "ime" | "altgr" } {
  if (event.isComposing || event.keyCode === 229 || event.key === "Process") {
    return { passthrough: "ime" };
  }
  if (
    (platform === "windows" && event.ctrlKey && event.altKey) ||
    event.getModifierState("AltGraph")
  ) {
    return { passthrough: "altgr" };
  }
  const ctrl =
    (event.ctrlKey && map.ctrl === "ctrl") ||
    (event.altKey && map.alt === "ctrl") ||
    (event.metaKey && map.meta === "ctrl");
  const alt =
    (event.ctrlKey && map.ctrl === "alt") ||
    (event.altKey && map.alt === "alt") ||
    (event.metaKey && map.meta === "alt");
  const cmd =
    (event.ctrlKey && map.ctrl === "cmd") ||
    (event.altKey && map.alt === "cmd") ||
    (event.metaKey && map.meta === "cmd");
  const remappedOption = event.altKey && map.alt !== "alt";
  return {
    key: remappedOption ? keyWithoutOption(event) : event.key,
    code: event.code,
    ctrl,
    alt,
    shift: event.shiftKey,
    cmd,
    remapped:
      remappedOption ||
      (event.ctrlKey && map.ctrl !== "ctrl") ||
      (event.metaKey && map.meta !== "cmd"),
  };
}

export function shortcutEventFromLogicalKey({ key, code, ctrl, alt, cmd, shift }: LogicalKeyEvent) {
  return { key, code, ctrlKey: ctrl, altKey: alt, metaKey: cmd, shiftKey: shift };
}

export type ShortcutGroupId =
  "general" | "chats" | "navigation" | "view" | "slash" | "questionCard" | "workspace" | "files";
export type ShortcutScope =
  | "global"
  | "composer"
  | "suggestions"
  | "questionCard"
  | "annotation"
  | "approval"
  | "fileEditor"
  | "fileFullScreen"
  | "workspaceRow"
  | "workspaceTabStrip";

type ForkShortcutActionId =
  | "newSession"
  | "newWindow"
  | "commandPalette"
  | "findFile"
  | "openSettings"
  | "findSession"
  | "showShortcuts"
  | "sendMessage"
  | "stackComment"
  | "newLine"
  | "recallPreviousPrompt"
  | "recallNextPrompt"
  | "approvePrompt"
  | "openModelPicker"
  | "openPromptSnippets"
  | "cycleModel"
  | "cycleEffort"
  | "cyclePermissionMode"
  | "renameSession"
  | "previousPane"
  | "nextPane"
  | "splitTerminalColumns"
  | "splitTerminalRows"
  | "focusComposer"
  | "voiceDictation"
  | "stopResponse"
  | "recentSessions"
  | "previousSession"
  | "nextSession"
  | "pollSessions"
  | "archiveSession"
  | "pinnedSession"
  | "toggleViewMode"
  | "toggleConversationsSidebar"
  | "toggleWorkspaceSidebar"
  | "addComment"
  | "toggleAnnotationMode"
  | "searchWorkspaceContents"
  | "selectWorkspaceTab1"
  | "selectWorkspaceTab2"
  | "selectWorkspaceTab3"
  | "selectWorkspaceTab4"
  | "newBrowserTab"
  | "newShell"
  | "previousSuggestion"
  | "nextSuggestion"
  | "applySuggestion"
  | "dismissSuggestions"
  | "focusQuestionCard"
  | "questionCardPreviousOption"
  | "questionCardNextOption"
  | "questionCardSelectOption"
  | "questionCardNextOrSubmit"
  | "questionCardPreviousQuestion"
  | "questionCardNextQuestion"
  | "questionCardLeave"
  | "questionCardCancel"
  | "questionCardCancelAndInterrupt";

export type ShortcutActionId = ForkShortcutActionId | RegistryPreferenceActionId;

export interface ShortcutDefinition {
  id: ShortcutActionId;
  label: string;
  group: ShortcutGroupId;
  scope: ShortcutScope;
  defaultBindings: ShortcutChord[];
  enabledByDefault?: boolean;
  note?: string;
}

const chord = (code: string, modifiers: ShortcutModifier[] = []): ShortcutChord => ({
  code,
  modifiers,
});

const WORKSPACE_TAB_NOTE =
  "Not set by default. Focusing the workspace tabs and pressing the number also works.";

const FORK_SHORTCUT_DEFINITIONS: Record<ForkShortcutActionId, ShortcutDefinition> = {
  cycleModel: {
    id: "cycleModel",
    label: "Cycle model",
    group: "chats",
    scope: "global",
    defaultBindings: [chord("KeyM", ["control", "alt"])],
  },
  cycleEffort: {
    id: "cycleEffort",
    label: "Cycle reasoning effort",
    group: "chats",
    scope: "global",
    defaultBindings: [chord("KeyE", ["control", "alt"])],
  },
  cyclePermissionMode: {
    id: "cyclePermissionMode",
    label: "Cycle permission mode (in session)",
    group: "chats",
    scope: "composer",
    defaultBindings: [chord("Tab", ["shift"])],
  },
  renameSession: {
    id: "renameSession",
    label: "Rename current session",
    group: "general",
    scope: "global",
    defaultBindings: [chord("KeyR", ["primary", "alt"])],
  },
  previousPane: {
    id: "previousPane",
    label: "Focus previous pane",
    group: "view",
    scope: "global",
    defaultBindings: [chord("BracketLeft", ["primary", "alt", "shift"])],
  },
  nextPane: {
    id: "nextPane",
    label: "Focus next pane",
    group: "view",
    scope: "global",
    defaultBindings: [chord("BracketRight", ["primary", "alt", "shift"])],
  },
  splitTerminalColumns: {
    id: "splitTerminalColumns",
    label: "Split terminal right",
    group: "view",
    scope: "global",
    defaultBindings: [chord("Backslash", ["primary", "alt", "shift"])],
  },
  splitTerminalRows: {
    id: "splitTerminalRows",
    label: "Split terminal down",
    group: "view",
    scope: "global",
    defaultBindings: [chord("Minus", ["primary", "alt"])],
  },
  newSession: {
    id: "newSession",
    label: "Start a new session",
    group: "general",
    scope: "global",
    defaultBindings: [chord("KeyO", ["primary", "shift"])],
  },
  newWindow: {
    id: "newWindow",
    label: "New window",
    group: "general",
    scope: "global",
    defaultBindings: [chord("KeyN", ["primary", "shift"])],
  },
  commandPalette: {
    id: "commandPalette",
    label: "Open command palette",
    group: "general",
    scope: "global",
    defaultBindings: [chord("KeyK", ["primary"])],
  },
  findFile: {
    id: "findFile",
    label: "Go to file",
    group: "general",
    scope: "global",
    defaultBindings: [chord("KeyP", ["primary"])],
  },
  openSettings: {
    id: "openSettings",
    label: "Open Settings",
    group: "general",
    scope: "global",
    defaultBindings: [chord("Comma", ["primary", "alt"])],
  },
  findSession: {
    id: "findSession",
    label: "Find a session by name",
    group: "general",
    scope: "global",
    defaultBindings: [chord("KeyS", ["primary", "alt"])],
  },
  showShortcuts: {
    id: "showShortcuts",
    label: "Show keyboard shortcuts",
    group: "general",
    scope: "global",
    defaultBindings: [chord("Slash", ["primary"])],
  },
  sendMessage: {
    id: "sendMessage",
    label: "Send message",
    group: "chats",
    scope: "composer",
    defaultBindings: [chord("Enter")],
  },
  stackComment: {
    id: "stackComment",
    label: "Stack comment",
    group: "chats",
    scope: "annotation",
    defaultBindings: [chord("Enter", ["alt"])],
  },
  newLine: {
    id: "newLine",
    label: "New line in message",
    group: "chats",
    scope: "composer",
    defaultBindings: [chord("Enter", ["shift"]), chord("Enter", ["alt"])],
  },
  recallPreviousPrompt: {
    id: "recallPreviousPrompt",
    label: "Recall previous prompt",
    group: "chats",
    scope: "composer",
    defaultBindings: [chord("ArrowUp")],
  },
  recallNextPrompt: {
    id: "recallNextPrompt",
    label: "Recall next prompt",
    group: "chats",
    scope: "composer",
    defaultBindings: [chord("ArrowDown")],
  },
  approvePrompt: {
    id: "approvePrompt",
    label: "Accept approval prompt",
    group: "chats",
    scope: "global",
    defaultBindings: [chord("Enter", ["primary"])],
  },
  openModelPicker: {
    id: "openModelPicker",
    label: "Open model picker",
    group: "chats",
    scope: "global",
    defaultBindings: [chord("KeyM", ["control", "shift"])],
  },
  openPromptSnippets: {
    id: "openPromptSnippets",
    label: "Open saved prompts",
    group: "chats",
    scope: "global",
    defaultBindings: [chord("KeyP", ["alt", "shift"])],
  },
  focusComposer: {
    id: "focusComposer",
    label: "Focus chat input",
    group: "chats",
    scope: "global",
    defaultBindings: [chord("KeyL", ["control", "shift"])],
  },
  voiceDictation: {
    id: "voiceDictation",
    label: "Toggle voice dictation",
    group: "chats",
    scope: "global",
    defaultBindings: [chord("KeyV", ["primary", "alt"])],
  },
  stopResponse: {
    id: "stopResponse",
    label: "Stop response",
    group: "chats",
    scope: "composer",
    defaultBindings: [chord("Escape")],
  },
  recentSessions: {
    id: "recentSessions",
    label: "Switch recent sessions",
    group: "navigation",
    scope: "global",
    defaultBindings: [chord("Tab", ["control"])],
    note: "Desktop app. Hold the modifier and press the key again to cycle (Shift goes back); release to switch. Inside an embedded browser page only the default Ctrl+Tab works.",
  },
  previousSession: {
    id: "previousSession",
    label: "Previous session",
    group: "navigation",
    scope: "global",
    defaultBindings: [chord("BracketLeft", ["primary"])],
  },
  nextSession: {
    id: "nextSession",
    label: "Next session",
    group: "navigation",
    scope: "global",
    defaultBindings: [chord("BracketRight", ["primary"])],
  },
  pollSessions: {
    id: "pollSessions",
    label: "Poll sessions",
    group: "navigation",
    scope: "global",
    defaultBindings: [chord("Backquote", ["alt"])],
    note: "Jumps to the next session waiting for your answer.",
  },
  archiveSession: {
    id: "archiveSession",
    label: "Archive current session",
    group: "navigation",
    scope: "global",
    defaultBindings: [chord("KeyW", ["alt"])],
  },
  pinnedSession: {
    id: "pinnedSession",
    label: "Jump to pinned session (1–10)",
    group: "navigation",
    scope: "global",
    defaultBindings: [chord("Digit*", ["primary", "alt"])],
  },
  toggleViewMode: {
    id: "toggleViewMode",
    label: "Toggle Chat / Terminal view",
    group: "view",
    scope: "global",
    defaultBindings: [chord("Backslash", ["primary", "alt"])],
  },
  toggleConversationsSidebar: {
    id: "toggleConversationsSidebar",
    label: "Toggle conversations sidebar",
    group: "view",
    scope: "global",
    defaultBindings: [chord("BracketLeft", ["primary", "alt"])],
  },
  toggleWorkspaceSidebar: {
    id: "toggleWorkspaceSidebar",
    label: "Focus or close workspace sidebar",
    group: "view",
    scope: "global",
    defaultBindings: [chord("BracketRight", ["primary", "alt"])],
  },
  addComment: {
    id: "addComment",
    label: "Add comment",
    group: "view",
    scope: "annotation",
    defaultBindings: [chord("KeyC", ["alt", "shift"])],
  },
  toggleAnnotationMode: {
    id: "toggleAnnotationMode",
    label: "Toggle annotation mode",
    group: "view",
    scope: "global",
    defaultBindings: [chord("KeyV", ["alt", "shift"])],
  },
  selectWorkspaceTab1: {
    id: "selectWorkspaceTab1",
    label: "Select workspace tab 1",
    group: "view",
    scope: "global",
    defaultBindings: [],
    note: WORKSPACE_TAB_NOTE,
  },
  selectWorkspaceTab2: {
    id: "selectWorkspaceTab2",
    label: "Select workspace tab 2",
    group: "view",
    scope: "global",
    defaultBindings: [],
    note: WORKSPACE_TAB_NOTE,
  },
  selectWorkspaceTab3: {
    id: "selectWorkspaceTab3",
    label: "Select workspace tab 3",
    group: "view",
    scope: "global",
    defaultBindings: [],
    note: WORKSPACE_TAB_NOTE,
  },
  selectWorkspaceTab4: {
    id: "selectWorkspaceTab4",
    label: "Select workspace tab 4",
    group: "view",
    scope: "global",
    defaultBindings: [],
    note: WORKSPACE_TAB_NOTE,
  },
  searchWorkspaceContents: {
    id: "searchWorkspaceContents",
    label: "Search workspace contents",
    group: "view",
    scope: "global",
    defaultBindings: [chord("KeyF", ["primary", "shift"])],
  },
  newBrowserTab: {
    id: "newBrowserTab",
    label: "Open a new browser tab",
    group: "view",
    scope: "global",
    defaultBindings: [chord("KeyB", ["primary", "alt"])],
  },
  newShell: {
    id: "newShell",
    label: "Open a new shell",
    group: "view",
    scope: "global",
    defaultBindings: [chord("Backquote", ["control"])],
  },
  previousSuggestion: {
    id: "previousSuggestion",
    label: "Previous suggestion",
    group: "slash",
    scope: "suggestions",
    defaultBindings: [chord("ArrowUp")],
  },
  nextSuggestion: {
    id: "nextSuggestion",
    label: "Next suggestion",
    group: "slash",
    scope: "suggestions",
    defaultBindings: [chord("ArrowDown")],
  },
  applySuggestion: {
    id: "applySuggestion",
    label: "Apply highlighted command",
    group: "slash",
    scope: "suggestions",
    defaultBindings: [chord("Tab"), chord("Enter")],
  },
  dismissSuggestions: {
    id: "dismissSuggestions",
    label: "Dismiss menu",
    group: "slash",
    scope: "suggestions",
    defaultBindings: [chord("Escape")],
  },
  focusQuestionCard: {
    id: "focusQuestionCard",
    label: "Focus question card",
    group: "questionCard",
    scope: "global",
    defaultBindings: [chord("KeyG", ["alt", "shift"])],
  },
  questionCardPreviousOption: {
    id: "questionCardPreviousOption",
    label: "Previous option",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [chord("ArrowUp")],
  },
  questionCardNextOption: {
    id: "questionCardNextOption",
    label: "Next option",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [chord("ArrowDown")],
  },
  questionCardSelectOption: {
    id: "questionCardSelectOption",
    label: "Select option",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [chord("Space")],
  },
  questionCardNextOrSubmit: {
    id: "questionCardNextOrSubmit",
    label: "Next question, or submit on the last",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [chord("Enter", ["primary"])],
  },
  questionCardPreviousQuestion: {
    id: "questionCardPreviousQuestion",
    label: "Previous question",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [chord("ArrowLeft")],
  },
  questionCardNextQuestion: {
    id: "questionCardNextQuestion",
    label: "Next question",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [chord("ArrowRight")],
  },
  questionCardLeave: {
    id: "questionCardLeave",
    label: "Leave card",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [chord("Escape")],
  },
  questionCardCancel: {
    id: "questionCardCancel",
    label: "Cancel question",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [],
  },
  questionCardCancelAndInterrupt: {
    id: "questionCardCancelAndInterrupt",
    label: "Cancel & interrupt",
    group: "questionCard",
    scope: "questionCard",
    defaultBindings: [],
  },
};

export const DEFAULT_SHORTCUT_DEFINITIONS = {
  ...FORK_SHORTCUT_DEFINITIONS,
  ...Object.fromEntries(
    REGISTRY_PREFERENCE_ACTIONS.map((id) => [
      id,
      {
        id,
        label: registryPreferenceLabel(id),
        group: registryPreferenceGroup(shortcutBinding(id)),
        scope: registryPreferenceScope(id),
        defaultBindings: [],
      } satisfies ShortcutDefinition,
    ]),
  ),
} as Record<ShortcutActionId, ShortcutDefinition>;

export const SHORTCUT_ACTION_IDS = Object.keys(DEFAULT_SHORTCUT_DEFINITIONS) as ShortcutActionId[];

export interface ShortcutActionPreference {
  common?: ShortcutChord[];
  platformOverrides?: Partial<Record<ShortcutPlatform, ShortcutChord[]>>;
  enabled?: boolean;
}

export interface KeyboardShortcutPreferences {
  version: 1;
  actions: Partial<Record<ShortcutActionId, ShortcutActionPreference>>;
  /** macOS only: keep default shortcuts on Windows key positions. Omitted when off. */
  macWindowsKeyPositions?: true;
}

export interface ShortcutDefaultContext {
  submitWithModEnter?: boolean;
  nativeShell?: boolean;
  desktopMenu?: boolean;
  goMenu?: boolean;
  page?: ShortcutEditorContext;
}

export const KEYBOARD_SHORTCUTS_STORAGE_KEY = "omnigent:keyboard-shortcut-preferences";
export const KEYBOARD_SHORTCUTS_CHANGED_EVENT = "omnigent:keyboard-shortcuts-changed";
export const SHORTCUT_RECORDING_CHANGED_EVENT = "omnigent:shortcut-recording-changed";
let shortcutRecordingActive = false;

export function setShortcutRecordingActive(active: boolean): void {
  if (shortcutRecordingActive === active) return;
  shortcutRecordingActive = active;
  if (typeof window !== "undefined")
    window.dispatchEvent(new Event(SHORTCUT_RECORDING_CHANGED_EVENT));
}

export function isShortcutRecordingActive(): boolean {
  return shortcutRecordingActive;
}

function emptyPreferences(): KeyboardShortcutPreferences {
  return { version: 1, actions: {} };
}
let lastPreferences: { raw: string; value: KeyboardShortcutPreferences } | undefined;
const MODIFIER_ORDER: ShortcutModifier[] = ["primary", "control", "meta", "alt", "shift"];

export function currentShortcutPlatform(): ShortcutPlatform {
  if (typeof navigator === "undefined") return "windows";
  const uaData = (navigator as Navigator & { userAgentData?: { platform?: string } }).userAgentData;
  const value = uaData?.platform ?? navigator.platform ?? navigator.userAgent ?? "";
  if (/Mac|iPhone|iPad|iPod/i.test(value)) return "macos";
  if (/Linux|X11/i.test(value)) return "linux";
  return "windows";
}

function isModifier(value: unknown): value is ShortcutModifier {
  return MODIFIER_ORDER.includes(value as ShortcutModifier);
}

export function normalizeShortcutChord(value: unknown): ShortcutChord | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as { code?: unknown; modifiers?: unknown };
  if (typeof raw.code !== "string" || raw.code.length === 0 || raw.code.length > 64) return null;
  if (!Array.isArray(raw.modifiers) || !raw.modifiers.every(isModifier)) return null;
  const rawModifiers = raw.modifiers as ShortcutModifier[];
  const modifiers = MODIFIER_ORDER.filter((modifier) => rawModifiers.includes(modifier));
  return { code: raw.code, modifiers };
}

function normalizeChord(value: unknown): ShortcutChord | null {
  return normalizeShortcutChord(value);
}

function normalizeBindings(value: unknown): ShortcutChord[] | null {
  if (!Array.isArray(value) || value.length > 4) return null;
  const bindings = value.map(normalizeChord);
  return bindings.every((binding): binding is ShortcutChord => binding !== null) ? bindings : null;
}

export function normalizeActionPreference(value: unknown): ShortcutActionPreference | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as {
    common?: unknown;
    platformOverrides?: unknown;
    enabled?: unknown;
  };
  const preference: ShortcutActionPreference = {};
  if (raw.common !== undefined) {
    const common = normalizeBindings(raw.common);
    if (!common?.length) return null;
    preference.common = common;
  }
  if (raw.enabled !== undefined) {
    if (typeof raw.enabled !== "boolean") return null;
    preference.enabled = raw.enabled;
  }
  if (raw.platformOverrides !== undefined) {
    if (!raw.platformOverrides || typeof raw.platformOverrides !== "object") return null;
    const overrides: Partial<Record<ShortcutPlatform, ShortcutChord[]>> = {};
    for (const platform of ["macos", "windows", "linux"] as const) {
      const candidate = (raw.platformOverrides as Record<string, unknown>)[platform];
      if (candidate === undefined) continue;
      // [] explicitly unbinds one platform, missing means inherit the common chord.
      const bindings = normalizeBindings(candidate);
      if (!bindings) return null;
      overrides[platform] = bindings;
    }
    preference.platformOverrides = overrides;
  }
  return preference;
}

export function readKeyboardShortcutPreferences(): KeyboardShortcutPreferences {
  if (typeof window === "undefined") return emptyPreferences();
  try {
    const raw = window.localStorage.getItem(KEYBOARD_SHORTCUTS_STORAGE_KEY);
    if (!raw) return emptyPreferences();
    if (lastPreferences?.raw === raw) return lastPreferences.value;
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return emptyPreferences();
    const record = parsed as {
      version?: unknown;
      actions?: unknown;
      macWindowsKeyPositions?: unknown;
    };
    if (record.version !== 1 || !record.actions || typeof record.actions !== "object") {
      return emptyPreferences();
    }
    const actions: KeyboardShortcutPreferences["actions"] = {};
    for (const actionId of SHORTCUT_ACTION_IDS) {
      const candidate = (record.actions as Record<string, unknown>)[actionId];
      if (candidate === undefined) continue;
      const normalized = normalizeActionPreference(candidate);
      if (normalized) actions[actionId] = normalized;
    }
    const value: KeyboardShortcutPreferences = {
      version: 1,
      actions,
      ...(record.macWindowsKeyPositions === true ? { macWindowsKeyPositions: true as const } : {}),
    };
    lastPreferences = { raw, value };
    return value;
  } catch {
    return emptyPreferences();
  }
}

// Writers must not mutate the cached snapshot. The same raw value can return after a reset.
function editablePreferences(): KeyboardShortcutPreferences {
  const current = readKeyboardShortcutPreferences();
  return { ...current, actions: { ...current.actions } };
}

function persistKeyboardShortcutPreferences(preferences: KeyboardShortcutPreferences): void {
  if (typeof window === "undefined") return;
  try {
    // The macWindowsKeyPositions flag alone is a meaningful record: keeping it
    // must not be cleared just because no action was customized.
    const shouldStore =
      Object.keys(preferences.actions).length > 0 || preferences.macWindowsKeyPositions === true;
    if (shouldStore) {
      window.localStorage.setItem(KEYBOARD_SHORTCUTS_STORAGE_KEY, JSON.stringify(preferences));
    } else {
      window.localStorage.removeItem(KEYBOARD_SHORTCUTS_STORAGE_KEY);
    }
    window.dispatchEvent(new Event(KEYBOARD_SHORTCUTS_CHANGED_EVENT));
    queueUserPreferencePatch("keyboard_shortcuts", shouldStore ? preferences : null);
  } catch {
    // Keyboard shortcuts must retain their defaults when storage is unavailable.
  }
}

function withoutAction(
  actions: KeyboardShortcutPreferences["actions"],
  actionId: ShortcutActionId,
): KeyboardShortcutPreferences["actions"] {
  return Object.fromEntries(
    Object.entries(actions).filter(([candidate]) => candidate !== actionId),
  ) as KeyboardShortcutPreferences["actions"];
}

function withoutPlatform(
  overrides: Partial<Record<ShortcutPlatform, ShortcutChord[]>>,
  platform: ShortcutPlatform,
): Partial<Record<ShortcutPlatform, ShortcutChord[]>> {
  return Object.fromEntries(
    Object.entries(overrides).filter(([candidate]) => candidate !== platform),
  ) as Partial<Record<ShortcutPlatform, ShortcutChord[]>>;
}

export function writeShortcutPreference(
  actionId: ShortcutActionId,
  preference: ShortcutActionPreference,
): void {
  const preferences = editablePreferences();
  const hasOverrides = Object.keys(preference.platformOverrides ?? {}).length > 0;
  if (preference.common || preference.enabled !== undefined || hasOverrides) {
    preferences.actions[actionId] = preference;
  } else {
    preferences.actions = withoutAction(preferences.actions, actionId);
  }
  persistKeyboardShortcutPreferences(preferences);
}

export function resetShortcutPreference(actionId: ShortcutActionId): void {
  const preferences = editablePreferences();
  preferences.actions = withoutAction(preferences.actions, actionId);
  persistKeyboardShortcutPreferences(preferences);
}

export function deleteShortcutPlatformOverride(
  actionId: ShortcutActionId,
  platform: ShortcutPlatform,
): void {
  const preferences = editablePreferences();
  const preference = preferences.actions[actionId];
  if (!preference?.platformOverrides?.[platform]) return;
  const platformOverrides = withoutPlatform(preference.platformOverrides, platform);
  const next = { ...preference, platformOverrides };
  if (next.common || next.enabled !== undefined || Object.keys(platformOverrides).length > 0) {
    preferences.actions[actionId] = next;
  } else {
    preferences.actions = withoutAction(preferences.actions, actionId);
  }
  persistKeyboardShortcutPreferences(preferences);
}

export function readMacWindowsKeyPositions(): boolean {
  return readKeyboardShortcutPreferences().macWindowsKeyPositions === true;
}

export function writeMacWindowsKeyPositions(enabled: boolean): void {
  const preferences = editablePreferences();
  if (enabled) {
    preferences.macWindowsKeyPositions = true;
  } else {
    delete preferences.macWindowsKeyPositions;
  }
  persistKeyboardShortcutPreferences(preferences);
}

interface MacWindowsKeyPositionTakenKey {
  reason: string;
  /** True when macOS lets the user turn the system shortcut off. */
  freeable: boolean;
}

// ⌘ chords macOS reserves system-wide; a mapped default landing on one would
// fight the OS unless the user can free the system shortcut.
const MAC_WINDOWS_TAKEN_KEYS: Record<string, MacWindowsKeyPositionTakenKey> = {
  Backquote: {
    freeable: true,
    reason:
      "macOS uses ⌘` to move focus to the next window. To use it here, turn off System Settings → Keyboard → Keyboard Shortcuts → Keyboard → “Move focus to next window”.",
  },
  KeyW: { freeable: false, reason: "⌘W closes the window or tab" },
  KeyQ: { freeable: false, reason: "⌘Q quits the app" },
  KeyN: { freeable: false, reason: "⌘N opens a new window" },
  KeyT: { freeable: false, reason: "⌘T opens a new tab" },
  KeyH: { freeable: false, reason: "⌘H hides the app" },
  KeyM: { freeable: false, reason: "⌘M minimizes the window" },
  Enter: { freeable: false, reason: "⌘↵ is the composer's send-all key" },
};

// These positions already have a literal Control or Command owner, including native menus.
const MAC_FIXED_POSITIONS = new Map([
  ["C:BracketLeft", "Control+[ switches to the previous recent session"],
  ["C:BracketRight", "Control+] switches to the next recent session"],
  ["CS:BracketLeft", "Control+Shift+[ folds code"],
  ["CS:BracketRight", "Control+Shift+] unfolds code"],
  ["CM:KeyP", "Control+Command+P opens Go to File"],
  ["CM:KeyF", "Control+Command+F toggles macOS full screen"],
  ["CS:KeyL", "Control+Shift+L focuses the composer"],
  ["MS:KeyA", "Command+Shift+A archives the session"],
]);

function macWindowsKeyPositionChord(binding: ShortcutChord): ShortcutChord {
  // A literal Control plus Command is already a two-modifier shortcut. Never collapse it.
  if (binding.modifiers.includes("primary") && binding.modifiers.includes("control"))
    return binding;
  const mapped: ShortcutModifier[] = binding.modifiers.map((modifier) =>
    modifier === "primary" ? "control" : modifier === "alt" ? "meta" : modifier,
  );
  return {
    code: binding.code,
    modifiers: MODIFIER_ORDER.filter((modifier) => mapped.includes(modifier)),
  };
}

function macWindowsTakenKey(mapped: ShortcutChord): MacWindowsKeyPositionTakenKey | undefined {
  const reason = MAC_FIXED_POSITIONS.get(chordIdentity(mapped, "macos"));
  if (reason) return { reason, freeable: false };
  if (mapped.modifiers.length !== 1 || mapped.modifiers[0] !== "meta") return undefined;
  return MAC_WINDOWS_TAKEN_KEYS[mapped.code];
}

/** Map a default only. Explicit recordings and reserved positions retain their physical keys. */
export function macWindowsDefaultChord(binding: ShortcutChord): ShortcutChord {
  const mapped = macWindowsKeyPositionChord(binding);
  const taken = macWindowsTakenKey(mapped);
  return taken && !taken.freeable ? binding : mapped;
}

function rawDefaultShortcutBindings(
  actionId: ShortcutActionId,
  context: ShortcutDefaultContext,
  platform = currentShortcutPlatform(),
): ShortcutChord[] {
  if (isRegistryPreferenceActionId(actionId)) {
    return registryDefaultShortcutBindings(actionId, context, platform);
  }
  if (platform === "macos" && actionId === "stackComment") {
    return [chord("Enter", ["meta"])];
  }
  if (actionId === "focusQuestionCard" && platform === "macos") {
    return [chord("KeyG", ["meta", "shift"])];
  }
  if (actionId === "newSession") {
    const nativeShell = context.nativeShell ?? isNativeShell();
    return [nativeShell ? chord("KeyN", ["primary", "alt"]) : chord("KeyO", ["primary", "shift"])];
  }
  const nativeShell = context.nativeShell ?? isNativeShell();
  if (nativeShell && actionId === "openSettings") return [chord("Comma", ["primary"])];
  if (nativeShell && actionId === "toggleConversationsSidebar") return [chord("KeyB", ["primary"])];
  if (nativeShell && actionId === "toggleWorkspaceSidebar")
    return [chord("KeyB", ["primary", "shift"])];
  if (actionId === "sendMessage" && context.submitWithModEnter) {
    return [chord("Enter", ["primary"])];
  }
  if (actionId === "newLine" && context.submitWithModEnter) {
    return [chord("Enter"), chord("Enter", ["alt"])];
  }
  if (actionId === "pinnedSession" && context.nativeShell) {
    return [chord("Digit*", ["primary"])];
  }
  return DEFAULT_SHORTCUT_DEFINITIONS[actionId].defaultBindings;
}

export function defaultShortcutBindings(
  actionId: ShortcutActionId,
  context: ShortcutDefaultContext = {},
  platform = currentShortcutPlatform(),
): ShortcutChord[] {
  const defaults = rawDefaultShortcutBindings(actionId, context, platform);
  if (platform !== "macos" || !readMacWindowsKeyPositions()) return defaults;
  return defaults.map(macWindowsDefaultChord);
}

export function macWindowsKeyPositionNotes(
  actionId: ShortcutActionId,
  context: ShortcutDefaultContext = {},
  platform = currentShortcutPlatform(),
): string[] {
  if (platform !== "macos" || !readMacWindowsKeyPositions()) return [];
  const notes: string[] = [];
  for (const binding of rawDefaultShortcutBindings(actionId, context, platform)) {
    const mapped = macWindowsKeyPositionChord(binding);
    if (chordIdentity(mapped, "macos") === chordIdentity(binding, "macos")) continue;
    const taken = macWindowsTakenKey(mapped);
    if (!taken) continue;
    notes.push(
      taken.freeable
        ? taken.reason
        : `Keeps ${shortcutBindingLabels(binding, "macos").join("")}: ${taken.reason}.`,
    );
  }
  return notes;
}

export function resolveShortcutBindings(
  actionId: ShortcutActionId,
  platform = currentShortcutPlatform(),
  context: ShortcutDefaultContext = {},
): ShortcutChord[] {
  const preference = readKeyboardShortcutPreferences().actions[actionId];
  return (
    preference?.platformOverrides?.[platform] ??
    preference?.common ??
    defaultShortcutBindings(actionId, context, platform)
  );
}

export function isShortcutActionEnabled(actionId: ShortcutActionId): boolean {
  const preference = readKeyboardShortcutPreferences().actions[actionId];
  return preference?.enabled ?? DEFAULT_SHORTCUT_DEFINITIONS[actionId].enabledByDefault ?? true;
}

export function hasCustomShortcutBindings(actionId: ShortcutActionId): boolean {
  const preference = readKeyboardShortcutPreferences().actions[actionId];
  return Boolean(preference?.common || Object.keys(preference?.platformOverrides ?? {}).length > 0);
}

export function hasShortcutBindingOverride(
  actionId: ShortcutActionId,
  platform = currentShortcutPlatform(),
): boolean {
  const preference = readKeyboardShortcutPreferences().actions[actionId];
  return (
    preference?.common !== undefined || preference?.platformOverrides?.[platform] !== undefined
  );
}

function eventCode(event: Pick<KeyboardEvent, "code" | "key">): string {
  if (event.code) return event.code;
  if (/^[a-z]$/i.test(event.key)) return `Key${event.key.toUpperCase()}`;
  if (/^[0-9]$/.test(event.key)) return `Digit${event.key}`;
  const byKey: Record<string, string> = {
    Enter: "Enter",
    Escape: "Escape",
    Esc: "Escape",
    Tab: "Tab",
    ArrowUp: "ArrowUp",
    ArrowDown: "ArrowDown",
    ArrowLeft: "ArrowLeft",
    ArrowRight: "ArrowRight",
    " ": "Space",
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
  return byKey[event.key] ?? event.key;
}

export function shortcutChordFromEvent(
  event: Pick<KeyboardEvent, "key" | "code" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">,
): ShortcutChord | null {
  const code = eventCode(event);
  if (
    !code ||
    ["Control", "Meta", "Alt", "AltGraph", "Shift", "OS"].includes(event.key) ||
    [
      "ControlLeft",
      "ControlRight",
      "MetaLeft",
      "MetaRight",
      "AltLeft",
      "AltRight",
      "ShiftLeft",
      "ShiftRight",
    ].includes(code)
  ) {
    return null;
  }
  const modifiers: ShortcutModifier[] = [];
  if (event.ctrlKey) modifiers.push("control");
  if (event.metaKey) modifiers.push("meta");
  if (event.altKey) modifiers.push("alt");
  if (event.shiftKey) modifiers.push("shift");
  return { code, modifiers };
}

function resolvedModifierFlags(
  binding: ShortcutChord,
  platform: ShortcutPlatform,
): { ctrl: boolean; meta: boolean; alt: boolean; shift: boolean } {
  const modifiers = new Set(binding.modifiers);
  return {
    ctrl: modifiers.has("control") || (modifiers.has("primary") && platform !== "macos"),
    meta: modifiers.has("meta") || (modifiers.has("primary") && platform === "macos"),
    alt: modifiers.has("alt"),
    shift: modifiers.has("shift"),
  };
}

export function eventMatchesShortcut(
  event: Pick<KeyboardEvent, "code" | "key" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">,
  binding: ShortcutChord,
  platform = currentShortcutPlatform(),
  acceptEitherPrimary = false,
): boolean {
  const flags = resolvedModifierFlags(binding, platform);
  const usesPrimary = binding.modifiers.includes("primary");
  const primaryMatches =
    !usesPrimary ||
    (acceptEitherPrimary
      ? (event.ctrlKey || event.metaKey) && !(event.ctrlKey && event.metaKey)
      : event.ctrlKey === flags.ctrl && event.metaKey === flags.meta);
  if (
    !primaryMatches ||
    (!usesPrimary && event.ctrlKey !== flags.ctrl) ||
    (!usesPrimary && event.metaKey !== flags.meta) ||
    event.altKey !== flags.alt ||
    event.shiftKey !== flags.shift
  ) {
    return false;
  }
  const code = eventCode(event);
  return binding.code === "Digit*" ? /^Digit[0-9]$/.test(code) : code === binding.code;
}

export function eventMatchesShortcutAction(
  event: Pick<KeyboardEvent, "code" | "key" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">,
  actionId: ShortcutActionId,
  platform = currentShortcutPlatform(),
): boolean {
  if (
    shortcutRecordingActive ||
    ("isComposing" in event && event.isComposing) ||
    ("keyCode" in event && event.keyCode === 229) ||
    event.key === "Process" ||
    ("getModifierState" in event &&
      typeof event.getModifierState === "function" &&
      event.getModifierState("AltGraph"))
  )
    return false;
  return (
    isShortcutActionEnabled(actionId) &&
    resolveShortcutBindings(actionId, platform).some((binding) =>
      eventMatchesShortcut(event, binding, platform),
    )
  );
}

/** Local input shortcuts defer to IME composition and to the Settings recorder. */
export function ownsShortcutKey(event: KeyboardEvent): boolean {
  return !(
    event.defaultPrevented ||
    event.isComposing ||
    event.keyCode === 229 ||
    event.key === "Process" ||
    shortcutRecordingActive
  );
}

export function isPlainEnter(
  event: Pick<KeyboardEvent, "key" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">,
): boolean {
  return (
    event.key === "Enter" && !(event.ctrlKey || event.metaKey || event.altKey || event.shiftKey)
  );
}

/** A chord resolved to concrete modifier flags, for transports without a platform. */
export interface ResolvedShortcutChord {
  code: string;
  ctrl: boolean;
  meta: boolean;
  alt: boolean;
  shift: boolean;
}

export function resolvedShortcutChords(
  actionId: ShortcutActionId,
  platform = currentShortcutPlatform(),
  context: ShortcutDefaultContext = {},
): ResolvedShortcutChord[] {
  if (!isShortcutActionEnabled(actionId)) return [];
  return resolveShortcutBindings(actionId, platform, context).map((binding) => ({
    code: binding.code,
    ...resolvedModifierFlags(binding, platform),
  }));
}

// CodeMirror's save/history handlers run after the editable registry. These
// bindings and the platform's clipboard commands cannot be reassigned there.
const FIXED_EDITOR_KEYS: Record<string, string> = {
  KeyS: "Save",
  KeyZ: "Undo",
  KeyX: "Cut",
  KeyC: "Copy",
  KeyV: "Paste",
  KeyA: "Select all",
};

export function fixedEditorShortcut(
  binding: ShortcutChord,
  platform: ShortcutPlatform,
  key?: string,
): string | undefined {
  const { ctrl, meta, alt, shift } = resolvedModifierFlags(binding, platform);
  if (!ctrl && !meta && !alt && binding.code === "Tab") return shift ? "Outdent" : "Indent";
  const primary = platform === "macos" ? meta && !ctrl : ctrl && !meta;
  if (!primary || alt) return undefined;
  // CodeMirror also matches logical key names on non-US layouts.
  const logical = key && /^[a-z]$/i.test(key) ? `Key${key.toUpperCase()}` : binding.code;
  for (const code of [logical, binding.code]) {
    if (shift && code === "KeyZ") return "Redo";
    if (shift) continue;
    if (code === "KeyY" && platform !== "macos") return "Redo";
    if (Object.hasOwn(FIXED_EDITOR_KEYS, code)) return FIXED_EDITOR_KEYS[code];
  }
  return undefined;
}

export function shortcutChordIdentity(
  binding: ShortcutChord,
  platform = currentShortcutPlatform(),
): string {
  const flags = resolvedModifierFlags(binding, platform);
  return `${flags.ctrl ? "C" : ""}${flags.meta ? "M" : ""}${flags.alt ? "A" : ""}${flags.shift ? "S" : ""}:${binding.code}`;
}

function chordIdentity(binding: ShortcutChord, platform: ShortcutPlatform): string {
  return shortcutChordIdentity(binding, platform);
}

// Scopes fire under mutually exclusive focus: card actions only while focus is
// inside a card, composer/suggestions actions only while the composer has it.
// approvePrompt yields inside a card (its consumer checks the target), so the
// two can share ⌘↵ by design.
function canShareEvent(a: ShortcutActionId, b: ShortcutActionId): boolean {
  const scopeA = DEFAULT_SHORTCUT_DEFINITIONS[a].scope;
  const scopeB = DEFAULT_SHORTCUT_DEFINITIONS[b].scope;
  const isEditorScope = (scope: ShortcutScope) =>
    scope === "fileEditor" || scope === "fileFullScreen";
  if (
    (isEditorScope(scopeA) &&
      [
        "composer",
        "suggestions",
        "questionCard",
        "approval",
        "workspaceTabStrip",
        "workspaceRow",
      ].includes(scopeB)) ||
    (isEditorScope(scopeB) &&
      [
        "composer",
        "suggestions",
        "questionCard",
        "approval",
        "workspaceTabStrip",
        "workspaceRow",
      ].includes(scopeA))
  )
    return false;
  if (
    (scopeA === "workspaceRow" && scopeB === "workspaceTabStrip") ||
    (scopeB === "workspaceRow" && scopeA === "workspaceTabStrip")
  )
    return false;
  const isLocalInput = (scope: ShortcutScope) => scope === "annotation";
  if (scopeA !== scopeB && scopeA !== "global" && scopeB !== "global") {
    if (isLocalInput(scopeA) || isLocalInput(scopeB)) return false;
  }
  if (
    (isLocalInput(scopeA) && b === "approvePrompt") ||
    (isLocalInput(scopeB) && a === "approvePrompt")
  )
    return false;
  const isCard = (scope: ShortcutScope) => scope === "questionCard";
  if (isCard(scopeA) && (scopeB === "composer" || scopeB === "suggestions")) return false;
  if (isCard(scopeB) && (scopeA === "composer" || scopeA === "suggestions")) return false;
  if (isCard(scopeA) && b === "approvePrompt") return false;
  if (isCard(scopeB) && a === "approvePrompt") return false;
  return true;
}

/** Clearing the last override restores both the page and separate desktop accelerators. */
export function defaultShortcutAlternates(
  actionId: ShortcutActionId,
  platform: ShortcutPlatform,
  context: ShortcutDefaultContext,
): ShortcutChord[] {
  const extra = registryDefaultConflictChords(actionId, context, platform);
  return isRegistryPreferenceActionId(actionId) &&
    platform === "macos" &&
    readMacWindowsKeyPositions()
    ? extra.map(macWindowsDefaultChord)
    : extra;
}

export function findShortcutConflicts(
  actionId: ShortcutActionId,
  bindings: ShortcutChord[],
  platform = currentShortcutPlatform(),
  context: ShortcutDefaultContext = {},
): ShortcutActionId[] {
  const identities = new Set(bindings.map((binding) => chordIdentity(binding, platform)));
  return SHORTCUT_ACTION_IDS.filter((candidate) => {
    if (candidate === actionId) return false;
    if (context.page) {
      if (candidate === "newWindow" && !context.page.editableMenuShortcuts) return false;
      if (
        isRegistryPreferenceActionId(candidate) &&
        !registryPreferenceAvailable(candidate, context.page)
      ) {
        // A displayed but immutable menu accelerator still reserves its chord.
        return registryDefaultConflictChords(candidate, context, platform).some((binding) =>
          identities.has(chordIdentity(binding, platform)),
        );
      }
      if (candidate === "recentSessions" && context.page.quickPick) return false;
    }
    if (!canShareEvent(actionId, candidate)) {
      return false;
    }
    const candidateBindings = resolveShortcutBindings(candidate, platform, context);
    const extra = hasShortcutBindingOverride(candidate, platform)
      ? []
      : defaultShortcutAlternates(candidate, platform, context);
    return [...candidateBindings, ...extra].some((binding) => {
      const identity = chordIdentity(binding, platform);
      if (identities.has(identity)) return true;
      const range = /:Digit(?:\*|[0-9])$/;
      return (
        range.test(identity) &&
        [...identities].some(
          (recorded) =>
            range.test(recorded) &&
            (identity.endsWith(":Digit*") || recorded.endsWith(":Digit*")) &&
            identity.split(":")[0] === recorded.split(":")[0],
        )
      );
    });
  });
}

export function shortcutBindingLabels(
  binding: ShortcutChord,
  platform = currentShortcutPlatform(),
): string[] {
  const flags = resolvedModifierFlags(binding, platform);
  const labels: string[] = [];
  if (flags.ctrl) labels.push(platform === "macos" ? "⌃" : "Ctrl");
  if (flags.meta) labels.push(platform === "macos" ? "⌘" : "Meta");
  if (flags.alt) labels.push(platform === "macos" ? "⌥" : "Alt");
  if (flags.shift) labels.push("⇧");
  const keyLabels: Record<string, string> = {
    Enter: "↵",
    Escape: "Esc",
    Tab: "Tab",
    ArrowUp: "↑",
    ArrowDown: "↓",
    ArrowLeft: "←",
    ArrowRight: "→",
    Slash: "/",
    Backquote: "~",
    BracketLeft: "[",
    BracketRight: "]",
    Comma: ",",
    Period: ".",
    Backslash: "\\",
    Semicolon: ";",
    Quote: "'",
    Minus: "-",
    Equal: "=",
    Space: "Space",
    "Digit*": "1…9",
  };
  labels.push(keyLabels[binding.code] ?? binding.code.replace(/^Key/, "").replace(/^Digit/, ""));
  return labels;
}

const ARIA_KEY_CODES: Record<string, string> = {
  Comma: ",",
  Period: ".",
  Backslash: "\\",
  Slash: "/",
  BracketLeft: "[",
  BracketRight: "]",
  Backquote: "`",
  Semicolon: ";",
  Quote: "'",
  Minus: "-",
  Equal: "=",
  Space: "Space",
};

export function shortcutAriaKeys(
  binding: ShortcutChord,
  platform = currentShortcutPlatform(),
): string {
  const flags = resolvedModifierFlags(binding, platform);
  const parts: string[] = [];
  if (flags.ctrl) parts.push("Control");
  if (flags.meta) parts.push("Meta");
  if (flags.alt) parts.push("Alt");
  if (flags.shift) parts.push("Shift");
  const key = binding.code.startsWith("Key")
    ? binding.code.slice(3)
    : binding.code.startsWith("Digit")
      ? binding.code.slice(5)
      : (ARIA_KEY_CODES[binding.code] ?? binding.code);
  parts.push(key);
  return parts.join("+");
}
