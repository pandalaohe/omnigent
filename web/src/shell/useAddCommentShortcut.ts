import { useEffect, useRef } from "react";
import { isFocusInDialogOrMenu, isKeyOwningOverlayOpen, isTextEntry } from "@/lib/hotkeys";
import { eventMatchesShortcutAction, ownsShortcutKey } from "@/lib/keyboardShortcutPreferences";

export function isVisibleCommentSurface(element: Element): boolean {
  if (!element.isConnected || element.closest("[hidden], [inert], [aria-hidden='true']"))
    return false;
  const { visibility } = getComputedStyle(element);
  if (visibility === "hidden" || visibility === "collapse") return false;
  for (let ancestor: Element | null = element; ancestor; ancestor = ancestor.parentElement) {
    if (getComputedStyle(ancestor).display === "none") return false;
  }
  return true;
}

export function liveCommentSelection(
  surface: Element | null,
  selection = document.getSelection(),
): { range: Range; text: string } | null {
  if (!surface || !selection?.rangeCount || selection.isCollapsed) return null;
  const range = selection.getRangeAt(0);
  if (!surface.contains(range.commonAncestorContainer)) return null;
  const text = selection.toString();
  return text.trim() ? { range, text } : null;
}

let clearHeldKey: (() => void) | undefined;

/** A successful shortcut moves focus into the draft. Keep its held key out of that input. */
export function suppressAddCommentRepeats(code: string): void {
  if (!code) return;
  clearHeldKey?.();
  const onKeyDown = (event: KeyboardEvent) => {
    if (event.code !== code) return;
    if (!event.repeat) return clear();
    event.preventDefault();
    event.stopImmediatePropagation();
  };
  const onKeyUp = (event: KeyboardEvent) => {
    if (event.code === code) clear();
  };
  const clear = () => {
    window.removeEventListener("keydown", onKeyDown, true);
    window.removeEventListener("keyup", onKeyUp, true);
    window.removeEventListener("blur", clear);
    clearHeldKey = undefined;
  };
  clearHeldKey = clear;
  window.addEventListener("keydown", onKeyDown, true);
  window.addEventListener("keyup", onKeyUp, true);
  window.addEventListener("blur", clear);
}

interface AddCommentShortcutOptions {
  enabled: boolean;
  surface: () => Element | null | undefined;
  /** Editors with their own selection state must retain text focus. */
  editorFocused?: () => boolean;
  /** Read and commit this surface's live selection. */
  onAddComment: () => boolean;
}

export function useAddCommentShortcut(options: AddCommentShortcutOptions): void {
  const latest = useRef(options);
  latest.current = options;
  const { enabled } = options;
  useEffect(() => {
    if (!enabled) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.repeat || !ownsShortcutKey(event) || event.getModifierState("AltGraph")) return;
      if (!eventMatchesShortcutAction(event, "addComment")) return;
      const { surface, editorFocused, onAddComment } = latest.current;
      const owner = surface();
      if (!latest.current.enabled || !owner || !isVisibleCommentSurface(owner)) return;
      if (isFocusInDialogOrMenu() || isKeyOwningOverlayOpen(owner)) return;
      if (editorFocused && !editorFocused()) return;
      const belongsToSurface = (target: EventTarget | null) =>
        !(target instanceof Element) ||
        target === document.body ||
        target === document.documentElement ||
        (owner.contains(target) &&
          (editorFocused || !(target instanceof HTMLElement) || !isTextEntry(target)));
      if (!belongsToSurface(event.target) || !belongsToSurface(document.activeElement)) return;
      if (!onAddComment()) return;
      suppressAddCommentRepeats(event.code);
      event.preventDefault();
      event.stopImmediatePropagation();
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [enabled]);
}
