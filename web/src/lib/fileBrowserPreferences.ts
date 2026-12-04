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

export type ViewingMarkerMode = "checked" | "unchecked" | "hidden";

export interface FileBrowserPreferences {
  sendViewingMarker: ViewingMarkerMode;
}

const DEFAULT_VIEWING_MARKER_MODE: ViewingMarkerMode = "unchecked";

const CHANGE_EVENT = `${FILE_BROWSER_STORAGE_KEY}-change`;

/** Read the mode for rendering or delivery. Null means the preference could not be read. */
export function readAvailableViewingMarkerMode(): ViewingMarkerMode | null {
  if (typeof window === "undefined") return null;
  try {
    const parsed: unknown = JSON.parse(
      window.localStorage.getItem(FILE_BROWSER_STORAGE_KEY) ?? "null",
    );
    const mode =
      typeof parsed === "object" && parsed !== null && "sendViewingMarker" in parsed
        ? parsed.sendViewingMarker
        : parsed;
    if (mode === false || mode === "hidden") return "hidden";
    if (mode === "checked") return mode;
    return DEFAULT_VIEWING_MARKER_MODE;
  } catch {
    return null;
  }
}

export function readViewingMarkerMode(): ViewingMarkerMode {
  return readAvailableViewingMarkerMode() ?? DEFAULT_VIEWING_MARKER_MODE;
}

/** Notify same-tab subscribers that the persisted `file_browser` preferences changed. */
export function notifyFileBrowserPreferencesChanged(): void {
  if (typeof window !== "undefined") window.dispatchEvent(new Event(CHANGE_EVENT));
}

/** Persist the viewing-marker toggle and notify subscribers. */
export function writeViewingMarkerMode(mode: ViewingMarkerMode): boolean {
  if (typeof window === "undefined") return false;
  let saved = true;
  try {
    if (mode === DEFAULT_VIEWING_MARKER_MODE) {
      window.localStorage.removeItem(FILE_BROWSER_STORAGE_KEY);
    } else {
      const payload: FileBrowserPreferences = { sendViewingMarker: mode };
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

export function useViewingMarkerMode(): ViewingMarkerMode {
  return useSyncExternalStore(
    subscribeFileBrowserPreferences,
    readViewingMarkerMode,
    () => DEFAULT_VIEWING_MARKER_MODE,
  );
}

export function useAvailableViewingMarkerMode(): ViewingMarkerMode | null {
  return useSyncExternalStore(
    subscribeFileBrowserPreferences,
    readAvailableViewingMarkerMode,
    () => null,
  );
}
