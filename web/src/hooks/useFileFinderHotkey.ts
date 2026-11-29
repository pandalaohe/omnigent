// Cmd+P (Ctrl+P on Windows/Linux) opens or toggles the workspace fuzzy file finder
// and prevents the browser's Print dialog from appearing inside the app.

import { useEffect, useRef } from "react";
import { hasCommandModifier, isMacPlatform } from "@/lib/hotkeys";
import {
  currentShortcutPlatform,
  eventMatchesShortcutAction,
  isShortcutActionEnabled,
  isShortcutRecordingActive,
  type ShortcutPlatform,
} from "@/lib/keyboardShortcutPreferences";

const PTY_SURFACE = ".xterm";

function isNonComposableKey(event: globalThis.KeyboardEvent): boolean {
  if (event.isComposing || event.keyCode === 229) return false;
  if (typeof event.getModifierState === "function" && event.getModifierState("AltGraph")) {
    return false;
  }
  return true;
}

function resolvePlatform(isMac?: boolean): ShortcutPlatform {
  if (isMac === undefined) return currentShortcutPlatform();
  if (isMac) return "macos";
  const detected = currentShortcutPlatform();
  return detected === "linux" ? "linux" : "windows";
}

/** True when `event` is the browser's native Print chord (Cmd+P on macOS, Ctrl+P elsewhere). */
export function isBrowserPrintChord(
  event: globalThis.KeyboardEvent,
  isMac: boolean = isMacPlatform(),
): boolean {
  if (!isNonComposableKey(event)) return false;
  if (!hasCommandModifier(event, isMac) || event.altKey || event.shiftKey) return false;
  return event.code === "KeyP" || event.key.toLowerCase() === "p";
}

export function isFileFinderHotkey(event: globalThis.KeyboardEvent, isMac?: boolean): boolean {
  if (!isNonComposableKey(event)) return false;
  if (isShortcutRecordingActive() || !isShortcutActionEnabled("findFile")) return false;
  return eventMatchesShortcutAction(event, "findFile", resolvePlatform(isMac));
}

/**
 * Inside a focused xterm terminal, literal Ctrl+P belongs to PTY readline history
 * (leaving Cmd+P on macOS free to open the file finder from anywhere in the app).
 */
function terminalOwnsCtrlP(event: globalThis.KeyboardEvent): boolean {
  if (!event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return false;
  if (event.code !== "KeyP" && event.key.toLowerCase() !== "p") return false;
  const active = document.activeElement;
  return active instanceof Element && active.closest(PTY_SURFACE) !== null;
}

/**
 * Bind Cmd+P / Ctrl+P capture-phase on `window` to toggle the workspace file finder
 * without opening the browser print dialog.
 *
 * Browser Print suppression is held independently of whether `findFile` is disabled
 * or rebound, and applies on key-repeat events as well, so holding or pressing the
 * default print chord inside the app never opens the native Print dialog.
 */
export function useFileFinderHotkey(onToggle: () => void, enabled = true, isMac?: boolean): void {
  const latestToggle = useRef(onToggle);
  latestToggle.current = onToggle;

  useEffect(() => {
    if (!enabled) return;
    const platform = resolvePlatform(isMac);
    const mac = platform === "macos";
    const handler = (event: globalThis.KeyboardEvent): void => {
      if (isShortcutRecordingActive()) return;
      const inPtyCtrlP = terminalOwnsCtrlP(event);
      const wasDefaultPrevented = event.defaultPrevented;
      if (isBrowserPrintChord(event, mac) && !inPtyCtrlP) {
        event.preventDefault();
      }
      if (event.repeat || wasDefaultPrevented) return;
      if (!isFileFinderHotkey(event, isMac)) return;
      if (inPtyCtrlP) return;
      event.preventDefault();
      event.stopPropagation();
      latestToggle.current();
    };
    window.addEventListener("keydown", handler, true);
    return () => window.removeEventListener("keydown", handler, true);
  }, [enabled, isMac]);
}
