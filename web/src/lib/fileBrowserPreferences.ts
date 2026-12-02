/**
 * Persisted preferences for the file browser and its composer context.
 *
 * Lives under the `file_browser` preference namespace contract (`omnigent:file-browser`).
 * Server-side sync via `PATCH /v1/me/preferences/file_browser` is intentionally deferred
 * until `file_browser` is added to the server `USER_PREFERENCE_NAMESPACES` allowlist
 * so patching an older/unextended server never triggers a 422 rollback.
 */

import { useSyncExternalStore } from "react";

import { isStorageEventFor } from "./storedChoicePreference";

export const FILE_BROWSER_STORAGE_KEY = "omnigent:file-browser";

export interface FileBrowserPreferences {
  /** Whether outgoing user messages snapshot and append `[Viewing: <path>]` when viewing a file. */
  sendViewingMarker: boolean;
}

export const DEFAULT_SEND_VIEWING_MARKER = true;

export const DEFAULT_FILE_BROWSER_PREFERENCES: FileBrowserPreferences = {
  sendViewingMarker: DEFAULT_SEND_VIEWING_MARKER,
};

const CHANGE_EVENT = `${FILE_BROWSER_STORAGE_KEY}-change`;

function parseFileBrowserPreferences(raw: string | null): FileBrowserPreferences {
  if (raw === null) return DEFAULT_FILE_BROWSER_PREFERENCES;
  if (raw === "false") return { sendViewingMarker: false };
  if (raw === "true") return { sendViewingMarker: true };
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed === "boolean") return { sendViewingMarker: parsed };
    if (typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)) {
      const candidate = (parsed as { sendViewingMarker?: unknown }).sendViewingMarker;
      if (typeof candidate === "boolean") {
        return { sendViewingMarker: candidate };
      }
    }
  } catch {
    // Corrupted localStorage falls back cleanly to defaults.
  }
  return DEFAULT_FILE_BROWSER_PREFERENCES;
}

/** Read the persisted `file_browser` preferences, defaulting to viewing marker on. */
export function readFileBrowserPreferences(): FileBrowserPreferences {
  if (typeof window === "undefined") return DEFAULT_FILE_BROWSER_PREFERENCES;
  try {
    return parseFileBrowserPreferences(window.localStorage.getItem(FILE_BROWSER_STORAGE_KEY));
  } catch {
    return DEFAULT_FILE_BROWSER_PREFERENCES;
  }
}

/** Read whether the viewing marker should be shown above the composer and appended on send. */
export function readSendViewingMarker(): boolean {
  return readFileBrowserPreferences().sendViewingMarker;
}

/** Notify same-tab subscribers that the persisted `file_browser` preferences changed. */
export function notifyFileBrowserPreferencesChanged(): void {
  if (typeof window !== "undefined") window.dispatchEvent(new Event(CHANGE_EVENT));
}

/** Persist the viewing-marker toggle and notify subscribers. */
export function writeSendViewingMarker(enabled: boolean): boolean {
  if (typeof window === "undefined") return false;
  let saved = true;
  try {
    if (enabled === DEFAULT_SEND_VIEWING_MARKER) {
      window.localStorage.removeItem(FILE_BROWSER_STORAGE_KEY);
    } else {
      const payload: FileBrowserPreferences = { sendViewingMarker: enabled };
      window.localStorage.setItem(FILE_BROWSER_STORAGE_KEY, JSON.stringify(payload));
    }
  } catch {
    saved = false;
  }
  notifyFileBrowserPreferencesChanged();
  return saved;
}

/** Subscribe to `file_browser` preference changes across this tab and other tabs. */
export function subscribeFileBrowserPreferences(listener: () => void): () => void {
  const onStorage = (event: StorageEvent) => {
    if (isStorageEventFor(event, FILE_BROWSER_STORAGE_KEY)) listener();
  };
  window.addEventListener(CHANGE_EVENT, listener);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(CHANGE_EVENT, listener);
    window.removeEventListener("storage", onStorage);
  };
}

/** Reactive toggle for attaching `[Viewing: <path>]` to outgoing user messages. */
export function useSendViewingMarker(): boolean {
  return useSyncExternalStore(
    subscribeFileBrowserPreferences,
    readSendViewingMarker,
    () => DEFAULT_SEND_VIEWING_MARKER,
  );
}
