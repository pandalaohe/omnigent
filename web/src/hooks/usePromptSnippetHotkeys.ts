import { type RefObject, useEffect, useRef, useSyncExternalStore } from "react";

import { focusOwnsHotkey } from "@/hooks/useFocusComposerHotkey";
import { isKeyOwningOverlayOpen, isTextEntry } from "@/lib/hotkeys";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import {
  currentShortcutPlatform,
  eventMatchesShortcutAction,
  isShortcutActionEnabled,
  isShortcutRecordingActive,
} from "@/lib/keyboardShortcutPreferences";
import type { PromptSnippet } from "@/lib/promptSnippetPreferences";
import {
  findMatchingPromptSnippet,
  findSnippetShortcutConflicts,
} from "@/lib/promptSnippetShortcuts";

interface OpenerRegistration {
  id: string;
  open: () => void;
}

let openerStack: OpenerRegistration[] = [];
const openerListeners = new Set<() => void>();

function notifyOpenerListeners() {
  for (const listener of openerListeners) listener();
}

function registerPromptSnippetsOpener(id: string, open: () => void): () => void {
  openerStack = [...openerStack.filter((entry) => entry.id !== id), { id, open }];
  notifyOpenerListeners();
  return () => {
    const next = openerStack.filter((entry) => entry.id !== id);
    if (next.length !== openerStack.length) {
      openerStack = next;
      notifyOpenerListeners();
    }
  };
}

function subscribeActiveOpener(listener: () => void): () => void {
  openerListeners.add(listener);
  return () => openerListeners.delete(listener);
}

function getActiveOpenerSnapshot(): (() => void) | null {
  return openerStack.at(-1)?.open ?? null;
}

export function useActivePromptSnippetsOpener(): (() => void) | null {
  return useSyncExternalStore(subscribeActiveOpener, getActiveOpenerSnapshot, () => null);
}

export interface UsePromptSnippetHotkeysOptions {
  enabled?: boolean;
  pickerOpen: boolean;
  snippets: readonly PromptSnippet[];
  containerRef?: RefObject<HTMLElement | null>;
  paletteSourceId?: string;
  onTogglePicker: () => void;
  onOpenPicker: () => void;
  onInsertSnippet: (snippet: PromptSnippet) => void;
}

function anotherOverlayOwnsFocus(owner: HTMLElement | null): boolean {
  const active = document.activeElement;
  if (!active || active === document.body) return false;
  if (active.closest("[data-question-card]") !== null) return true;
  if (active.closest('[role="menu"], [role="listbox"], [role="alertdialog"]') !== null) return true;
  const dialog = active.closest('[role="dialog"]:not([data-workspace-sheet])');
  if (dialog && (!owner || !dialog.contains(owner))) return true;
  return false;
}

export function usePromptSnippetHotkeys({
  enabled = true,
  pickerOpen,
  snippets,
  containerRef,
  paletteSourceId,
  onTogglePicker,
  onOpenPicker,
  onInsertSnippet,
}: UsePromptSnippetHotkeysOptions): void {
  const latest = useRef({
    pickerOpen,
    snippets,
    onTogglePicker,
    onOpenPicker,
    onInsertSnippet,
  });
  latest.current = {
    pickerOpen,
    snippets,
    onTogglePicker,
    onOpenPicker,
    onInsertSnippet,
  };

  useEffect(() => {
    if (!enabled) return;

    const handleKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.repeat || event.defaultPrevented) return;
      if (isImeCompositionKeyEvent({ nativeEvent: event })) return;
      if (typeof event.getModifierState === "function" && event.getModifierState("AltGraph")) {
        return;
      }
      if (isShortcutRecordingActive() || focusOwnsHotkey()) return;

      const owner = containerRef?.current ?? null;
      const {
        pickerOpen: isOpen,
        snippets: currentSnippets,
        onTogglePicker: togglePicker,
        onInsertSnippet: insertSnippet,
      } = latest.current;

      if (isOpen) {
        if (
          isShortcutActionEnabled("openPromptSnippets") &&
          eventMatchesShortcutAction(event, "openPromptSnippets")
        ) {
          const pickerDialog =
            document.querySelector("[data-prompt-snippets-dialog]")?.closest('[role="dialog"]') ??
            null;
          const active = document.activeElement;
          if (
            !pickerDialog ||
            !active ||
            active === document.body ||
            pickerDialog.contains(active)
          ) {
            event.preventDefault();
            event.stopPropagation();
            togglePicker();
          }
        }
        return;
      }

      if (isKeyOwningOverlayOpen(owner) || anotherOverlayOwnsFocus(owner)) return;

      const active = document.activeElement;
      if (
        active instanceof HTMLElement &&
        isTextEntry(active) &&
        (!owner || !owner.contains(active))
      ) {
        return;
      }

      if (
        isShortcutActionEnabled("openPromptSnippets") &&
        eventMatchesShortcutAction(event, "openPromptSnippets")
      ) {
        event.preventDefault();
        event.stopPropagation();
        togglePicker();
        return;
      }

      const matched = findMatchingPromptSnippet(event, currentSnippets);
      if (!matched?.shortcut) return;
      const runtimeConflicts = findSnippetShortcutConflicts(matched.shortcut, {
        excludeSnippetId: matched.id,
        snippets: currentSnippets,
        platform: currentShortcutPlatform(),
      });
      if (runtimeConflicts.some((conflict) => conflict.kind !== "snippet")) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      insertSnippet(matched);
    };

    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [enabled, containerRef]);

  useEffect(() => {
    if (!enabled || !paletteSourceId) return;
    return registerPromptSnippetsOpener(paletteSourceId, () => latest.current.onOpenPicker());
  }, [enabled, paletteSourceId]);
}
