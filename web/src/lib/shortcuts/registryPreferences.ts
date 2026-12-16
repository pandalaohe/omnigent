import type {
  ShortcutActionId,
  ShortcutChord,
  ShortcutDefaultContext,
  ShortcutGroupId,
  ShortcutModifier,
  ShortcutPlatform,
  ShortcutScope,
} from "@/lib/keyboardShortcutPreferences";
import type { Chord } from "./chord";
import {
  currentShortcutEnvironment,
  shortcutBinding,
  type ShortcutBinding,
  type ShortcutId,
  type ShortcutEditorContext,
} from "./registryDefinitions";

/** Maps each editable action to the upstream registry row it supersedes, so no shortcut appears twice. */
const EXISTING_ACTION_TO_SHORTCUT_ID = {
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
  previousSession: "session.previous",
  nextSession: "session.next",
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
} satisfies Partial<Record<ShortcutActionId, ShortcutId>>;

/** Registry commands with their own settings, in registry order. Aliases use the original action. */
export const REGISTRY_PREFERENCE_ACTIONS = [
  "session.addSibling",
  "session.toggleUnread",
  "tab.close",
  "window.close",
  "session.pin",
  "session.fork",
  "app.quit",
  "composer.sendWithQueue",
  "approval.decline",
  "message.previous",
  "message.next",
  "history.back",
  "history.forward",
  "session.recent",
  "session.recentReverse",
  "workspace.tab",
  "tab.previous",
  "tab.next",
  "tab.reopen",
  "browser.reload",
  "browser.focusAddressBar",
  "fileViewer.exitFullScreen",
  "workspace.newTab",
  "workspace.closeTab",
  "workspace.reopenTab",
  "workspace.back",
  "workspace.forward",
  "workspace.moveTabLeft",
  "workspace.moveTabRight",
  "workspace.toggleFullScreen",
  "palette.text",
  "palette.files",
  "files.toggleTree",
  "find.open",
  "file.findAndReplace",
  "file.findInSelection",
  "file.goToLine",
  "file.toggleLineComment",
  "file.toggleBlockComment",
  "file.indentLines",
  "file.outdentLines",
  "file.moveLinesUp",
  "file.moveLinesDown",
  "file.copyLinesUp",
  "file.copyLinesDown",
  "file.deleteLines",
  "file.insertLineBelow",
  "file.insertLineAbove",
  "file.trimTrailingWhitespace",
  "file.undoCursor",
  "file.addCursorAbove",
  "file.addCursorBelow",
  "file.selectNextOccurrence",
  "file.selectAllOccurrences",
  "file.expandLineSelection",
  "file.columnSelectUp",
  "file.columnSelectDown",
  "file.columnSelectLeft",
  "file.columnSelectRight",
  "file.goToBracket",
  "file.fold",
  "file.unfold",
  "file.foldAll",
  "file.unfoldAll",
  "rows.openInNewTab",
  "pullRequests.removeSelected",
  "pullRequestStack.next",
  "pullRequestStack.previous",
] as const satisfies readonly ShortcutId[];

export type RegistryPreferenceActionId = (typeof REGISTRY_PREFERENCE_ACTIONS)[number];

const registryActions = new Set<string>(REGISTRY_PREFERENCE_ACTIONS);
export function isRegistryPreferenceActionId(
  actionId: ShortcutActionId,
): actionId is RegistryPreferenceActionId {
  return registryActions.has(actionId);
}

export const ACTION_TO_SHORTCUT_ID: Readonly<Partial<Record<ShortcutActionId, ShortcutId>>> = {
  ...EXISTING_ACTION_TO_SHORTCUT_ID,
  ...Object.fromEntries(REGISTRY_PREFERENCE_ACTIONS.map((id) => [id, id])),
};

const shortcutToAction = new Map<ShortcutId, ShortcutActionId>(
  Object.entries(ACTION_TO_SHORTCUT_ID).map(([action, id]) => [id, action as ShortcutActionId]),
);
shortcutToAction.set("browser.new", "newBrowserTab");
shortcutToAction.set("composer.newLineWithAlt", "newLine");
shortcutToAction.set("workspace.previousTab", "tab.previous");
shortcutToAction.set("workspace.nextTab", "tab.next");

export function registryPreferenceAction(id: ShortcutId): ShortcutActionId | undefined {
  return shortcutToAction.get(id);
}

const scopeOverrides: Partial<Record<RegistryPreferenceActionId, ShortcutScope>> = {
  "approval.decline": "approval",
  "composer.sendWithQueue": "composer",
  "rows.openInNewTab": "workspaceRow",
  "pullRequests.removeSelected": "workspaceRow",
  "pullRequestStack.next": "workspaceRow",
  "pullRequestStack.previous": "workspaceRow",
  "workspace.moveTabLeft": "workspaceTabStrip",
  "workspace.moveTabRight": "workspaceTabStrip",
  "workspace.tab": "workspaceTabStrip",
  "fileViewer.exitFullScreen": "fileFullScreen",
};

export function registryPreferenceGroup(binding: ShortcutBinding): ShortcutGroupId {
  if (binding.group === "panes") return "view";
  return binding.group;
}

export function registryPreferenceScope(id: RegistryPreferenceActionId): ShortcutScope {
  return scopeOverrides[id] ?? (shortcutBinding(id).group === "files" ? "fileEditor" : "global");
}

export function registryPreferenceLabel(id: RegistryPreferenceActionId): string {
  if (id === "workspace.tab") return "Pick a focused workspace tab by number";
  return shortcutBinding(id).label;
}

/** Whether the shortcut has a usable owner in the current UI. */
export function registryPreferenceAvailable(
  id: RegistryPreferenceActionId,
  context: ShortcutEditorContext,
): boolean {
  const binding = shortcutBinding(id);
  if (binding.desktopOnly && context.preventsKeyboardSubmit) return false;
  if ((id === "history.back" || id === "history.forward") && !context.electron) return false;
  if (
    (id === "session.pin" || id === "session.fork") &&
    context.mac === false &&
    !context.editableMenuShortcuts
  )
    return false;
  if (binding.flag === "quick_pick_palette" && !context.quickPick) {
    if (!(id === "session.pin" || id === "session.fork") || !context.editableMenuShortcuts) {
      return false;
    }
  }
  if (id === "pullRequests.removeSelected") return context.pullRequestsV2 === true;
  if (id === "pullRequestStack.next" || id === "pullRequestStack.previous") return true;
  if (
    (binding.group === "workspace" || binding.group === "files") &&
    !context.workspaceTabs &&
    id !== "find.open"
  )
    return false;
  if (id === "workspace.tab" && context.workspaceTabs) return false;
  if (id === "palette.text" && !context.contentSearch) return false;
  if (id === "session.addSibling") return context.siblingSessions;
  if (id === "composer.sendWithQueue" || id === "fileViewer.exitFullScreen") {
    return !context.preventsKeyboardSubmit;
  }
  if ((id === "browser.reload" || id === "browser.focusAddressBar") && !context.browser) {
    return false;
  }
  if (
    (id === "tab.previous" || id === "tab.next") &&
    context.workspaceTabs &&
    !context.desktopCommands
  )
    return true;
  if (binding.menuChords && binding.handler.scope === "elsewhere") {
    return context.editableMenuShortcuts === true;
  }
  if (id === "session.recent" || id === "session.recentReverse") return context.mac !== false;
  if (binding.menuChords && context.desktopCommands && !context.editableMenuShortcuts) {
    // A shell with immutable accelerators still owns the menu chord.
    return false;
  }
  return true;
}

export function registryChordToPreferenceChord(chord: Chord): ShortcutChord {
  const modifiers: ShortcutModifier[] = [];
  if (chord.mod) modifiers.push("primary");
  if (chord.ctrl) modifiers.push("control");
  if (chord.meta) modifiers.push("meta");
  if (chord.alt) modifiers.push("alt");
  if (chord.shift) modifiers.push("shift");
  const key = chord.key ?? "";
  const punctuation = {
    " ": "Space",
    "`": "Backquote",
    "-": "Minus",
    "=": "Equal",
    "[": "BracketLeft",
    "]": "BracketRight",
    "\\": "Backslash",
    ";": "Semicolon",
    "'": "Quote",
    ",": "Comma",
    ".": "Period",
    "/": "Slash",
  } as const;
  const code =
    chord.code ??
    (/^[a-z]$/i.test(key)
      ? `Key${key.toUpperCase()}`
      : /^\d$/.test(key)
        ? `Digit${key}`
        : (punctuation[key as keyof typeof punctuation] ?? key));
  return { code, modifiers };
}

export function preferenceChordToRegistryChord(binding: ShortcutChord): Chord {
  return {
    code: binding.code,
    recorded: true,
    ...(binding.modifiers.includes("primary") ? { mod: true } : {}),
    ...(binding.modifiers.includes("control") ? { ctrl: true } : {}),
    ...(binding.modifiers.includes("meta") ? { meta: true } : {}),
    ...(binding.modifiers.includes("alt") ? { alt: true } : {}),
    ...(binding.modifiers.includes("shift") ? { shift: true } : {}),
  };
}

function uniquePreferenceChords(chords: readonly Chord[]): ShortcutChord[] {
  const unique = new Map<string, ShortcutChord>();
  for (const chord of chords) {
    const binding = registryChordToPreferenceChord(chord);
    unique.set(`${binding.modifiers.join("+")}:${binding.code}`, binding);
  }
  return [...unique.values()];
}

export function registryDefaultShortcutBindings(
  id: RegistryPreferenceActionId,
  context: ShortcutDefaultContext,
  platform: ShortcutPlatform,
): ShortcutChord[] {
  if (id === "workspace.tab") {
    return [{ code: "Digit*", modifiers: [] }];
  }
  const binding = shortcutBinding(id);
  const environment = currentShortcutEnvironment({
    mac: platform === "macos",
    native: context.nativeShell,
    desktopMenu: context.desktopMenu,
    goMenu: context.goMenu,
    submitWithModEnter: context.submitWithModEnter,
  });
  if (
    !environment.desktopMenu &&
    context.page?.workspaceTabs &&
    (id === "tab.previous" || id === "tab.next")
  ) {
    return uniquePreferenceChords(
      shortcutBinding(id === "tab.previous" ? "workspace.previousTab" : "workspace.nextTab").chords(
        environment,
      ),
    );
  }
  return uniquePreferenceChords([
    ...binding.chords(environment),
    ...(binding.menuChords?.(environment) ?? []),
  ]);
}

export function registryDefaultConflictChords(
  actionId: ShortcutActionId,
  context: ShortcutDefaultContext,
  platform: ShortcutPlatform,
): ShortcutChord[] {
  const id = ACTION_TO_SHORTCUT_ID[actionId];
  if (!id) return [];
  const environment = currentShortcutEnvironment({
    mac: platform === "macos",
    native: context.nativeShell,
    desktopMenu: context.desktopMenu,
    goMenu: context.goMenu,
    submitWithModEnter: context.submitWithModEnter,
  });
  const binding = shortcutBinding(id);
  return uniquePreferenceChords([
    ...(binding.secondaryChords?.(environment) ?? []),
    ...(binding.menuChords?.(environment) ?? []),
    ...(!isRegistryPreferenceActionId(actionId) &&
    actionId !== "pinnedSession" &&
    actionId !== "previousSuggestion" &&
    actionId !== "nextSuggestion" &&
    actionId !== "questionCardNextOrSubmit" &&
    actionId !== "questionCardCancel" &&
    ((actionId !== "nextSession" && actionId !== "previousSession") || context.page?.quickPick)
      ? binding.chords(environment)
      : []),
  ]);
}
