/**
 * Persisted preferences for the file browser and its composer context.
 *
 * Lives under the `file_browser` preference namespace contract (`omnigent:file-browser`)
 * and syncs via `PATCH /v1/me/preferences/file_browser` using partial top-level keys.
 */

import { useSyncExternalStore } from "react";

import {
  isServerFolderPath,
  parseServerFolderPath,
  formatServerFolderPath,
} from "./serverFolderPaths";
import { isStorageEventFor } from "./storedChoicePreference";
import { queueUserPreferencePatch } from "./userPreferencesSync";

export const FILE_BROWSER_STORAGE_KEY = "omnigent:file-browser";

export type ViewingMarkerMode = "checked" | "unchecked" | "hidden";

export interface FileBrowserFavorite {
  hostId: string;
  path: string;
  addedAt?: number;
}

export interface FileBrowserPreferences {
  sendViewingMarker: ViewingMarkerMode;
  favorites: FileBrowserFavorite[];
  aliases: Record<string, string>;
}

const DEFAULT_VIEWING_MARKER_MODE: ViewingMarkerMode = "unchecked";
const DEFAULT_FILE_BROWSER_PREFERENCES: FileBrowserPreferences = Object.freeze({
  sendViewingMarker: DEFAULT_VIEWING_MARKER_MODE,
  favorites: [],
  aliases: {},
});

const CHANGE_EVENT = `${FILE_BROWSER_STORAGE_KEY}-change`;

let cachedRaw: string | null | undefined;
let cachedParsed: FileBrowserPreferences = DEFAULT_FILE_BROWSER_PREFERENCES;

function parseViewingMarkerMode(raw: unknown): ViewingMarkerMode {
  const mode =
    typeof raw === "object" && raw !== null && "sendViewingMarker" in raw
      ? (raw as { sendViewingMarker?: unknown }).sendViewingMarker
      : raw;
  if (mode === false || mode === "hidden") return "hidden";
  if (mode === "checked") return "checked";
  return DEFAULT_VIEWING_MARKER_MODE;
}

function canonicalLocationPath(path: string): string {
  const parsed = parseServerFolderPath(path);
  return parsed ? formatServerFolderPath(parsed.folderId, parsed.relativePath) : path;
}

/** Canonical lookup key for aliases of host or server folder locations. */
export function hostLocationAliasKey(hostId: string, path: string): string {
  const canonical = canonicalLocationPath(path);
  if (isServerFolderPath(canonical)) return canonical;
  return `host:${hostId.trim() || "local"}:${canonical}`;
}

export function defaultAliasForPath(path: string, fallbackName?: string): string {
  const parsed = parseServerFolderPath(path);
  if (parsed) {
    const base = fallbackName?.trim() || parsed.folderId;
    return parsed.relativePath
      ? (parsed.relativePath.split("/").filter(Boolean).at(-1) ?? base)
      : base;
  }
  const normalized = path.length > 1 ? path.replace(/\/+$/, "") : path;
  if (normalized === "/") return "/";
  const last = normalized.split(/[\\/]/).filter(Boolean).at(-1);
  return last || fallbackName?.trim() || "Workspace";
}

export function truncateMiddlePath(path: string, maxLength = 34): string {
  if (path.length <= maxLength || maxLength < 5) return path;
  const keep = maxLength - 1;
  const prefixLength = Math.max(2, Math.floor(keep * 0.42));
  const suffixLength = Math.max(2, keep - prefixLength);
  return `${path.slice(0, prefixLength)}…${path.slice(path.length - suffixLength)}`;
}

export function normalizeFileBrowserPreferences(raw: unknown): FileBrowserPreferences {
  const sendViewingMarker = parseViewingMarkerMode(raw);
  const obj =
    typeof raw === "object" && raw !== null && !Array.isArray(raw)
      ? (raw as { favorites?: unknown; aliases?: unknown })
      : null;

  const favorites: FileBrowserFavorite[] = [];
  const seenFavorites = new Set<string>();
  if (obj && Array.isArray(obj.favorites)) {
    for (const item of obj.favorites) {
      if (!item || typeof item !== "object" || Array.isArray(item)) continue;
      const entry = item as { hostId?: unknown; path?: unknown; addedAt?: unknown };
      if (typeof entry.hostId !== "string" || typeof entry.path !== "string") continue;
      const hostId = entry.hostId.trim() || "local";
      const path = canonicalLocationPath(entry.path.trim());
      if (!path) continue;
      const dedupeKey = `${hostId}\0${path}`;
      if (seenFavorites.has(dedupeKey)) continue;
      seenFavorites.add(dedupeKey);
      favorites.push({
        hostId,
        path,
        ...(typeof entry.addedAt === "number" && Number.isFinite(entry.addedAt)
          ? { addedAt: entry.addedAt }
          : {}),
      });
    }
  }

  const aliases: Record<string, string> = {};
  if (obj && obj.aliases && typeof obj.aliases === "object" && !Array.isArray(obj.aliases)) {
    for (const [key, value] of Object.entries(obj.aliases)) {
      if (!key || typeof value !== "string") continue;
      const trimmed = value.trim();
      if (trimmed) aliases[key] = trimmed;
    }
  }

  return { sendViewingMarker, favorites, aliases };
}

export function readFileBrowserPreferences(): FileBrowserPreferences {
  if (typeof window === "undefined") return DEFAULT_FILE_BROWSER_PREFERENCES;
  try {
    const raw = window.localStorage.getItem(FILE_BROWSER_STORAGE_KEY);
    if (raw === cachedRaw) return cachedParsed;
    const parsed = raw
      ? normalizeFileBrowserPreferences(JSON.parse(raw))
      : DEFAULT_FILE_BROWSER_PREFERENCES;
    cachedRaw = raw;
    cachedParsed = parsed;
    return parsed;
  } catch {
    cachedRaw = undefined;
    cachedParsed = DEFAULT_FILE_BROWSER_PREFERENCES;
    return cachedParsed;
  }
}

/** Read the mode for rendering or delivery. Null means the preference could not be read. */
export function readAvailableViewingMarkerMode(): ViewingMarkerMode | null {
  if (typeof window === "undefined") return null;
  try {
    const parsed: unknown = JSON.parse(
      window.localStorage.getItem(FILE_BROWSER_STORAGE_KEY) ?? "null",
    );
    return parseViewingMarkerMode(parsed);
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

function writeFileBrowserPreferences(
  next: FileBrowserPreferences,
  patch: Partial<FileBrowserPreferences>,
): boolean {
  if (typeof window === "undefined") return false;
  let saved = true;
  const isAllDefault =
    next.sendViewingMarker === DEFAULT_VIEWING_MARKER_MODE &&
    next.favorites.length === 0 &&
    Object.keys(next.aliases).length === 0;
  try {
    if (isAllDefault) {
      window.localStorage.removeItem(FILE_BROWSER_STORAGE_KEY);
      cachedRaw = null;
      cachedParsed = DEFAULT_FILE_BROWSER_PREFERENCES;
    } else {
      const payload: Partial<FileBrowserPreferences> = {
        sendViewingMarker: next.sendViewingMarker,
        ...(next.favorites.length > 0 ? { favorites: next.favorites } : {}),
        ...(Object.keys(next.aliases).length > 0 ? { aliases: next.aliases } : {}),
      };
      const serialized = JSON.stringify(payload);
      window.localStorage.setItem(FILE_BROWSER_STORAGE_KEY, serialized);
      cachedRaw = serialized;
      cachedParsed = next;
    }
  } catch {
    saved = false;
  }
  notifyFileBrowserPreferencesChanged();
  queueUserPreferencePatch("file_browser", patch);
  return saved;
}

/** Persist the viewing-marker toggle while preserving saved favorites and aliases. */
export function writeViewingMarkerMode(mode: ViewingMarkerMode): boolean {
  const current = readFileBrowserPreferences();
  const next: FileBrowserPreferences = {
    ...current,
    sendViewingMarker: mode,
  };
  return writeFileBrowserPreferences(next, { sendViewingMarker: mode });
}

export function isLocationFavorite(
  preferences: FileBrowserPreferences,
  hostId: string,
  path: string,
): boolean {
  const normHost = hostId.trim() || "local";
  const normPath = canonicalLocationPath(path.trim());
  if (!normPath) return false;
  return preferences.favorites.some(
    (entry) => entry.hostId === normHost && entry.path === normPath,
  );
}

export function addFavorite(hostId: string, path: string, alias?: string): boolean {
  const normHost = hostId.trim() || "local";
  const normPath = canonicalLocationPath(path.trim());
  if (!normPath) return false;
  const current = readFileBrowserPreferences();
  const exists = current.favorites.some(
    (entry) => entry.hostId === normHost && entry.path === normPath,
  );
  const nextFavorites = exists
    ? current.favorites
    : [...current.favorites, { hostId: normHost, path: normPath, addedAt: Date.now() }];
  let nextAliases = current.aliases;
  const patch: Partial<FileBrowserPreferences> = {};
  if (!exists) patch.favorites = nextFavorites;
  if (alias !== undefined) {
    const key = hostLocationAliasKey(normHost, normPath);
    const trimmed = alias.trim();
    nextAliases = trimmed
      ? { ...current.aliases, [key]: trimmed }
      : Object.fromEntries(
          Object.entries(current.aliases).filter(([existingKey]) => existingKey !== key),
        );
    patch.aliases = nextAliases;
  }
  if (Object.keys(patch).length === 0) return true;
  return writeFileBrowserPreferences(
    { ...current, favorites: nextFavorites, aliases: nextAliases },
    patch,
  );
}

export function removeFavorite(hostId: string, path: string): boolean {
  const normHost = hostId.trim() || "local";
  const normPath = canonicalLocationPath(path.trim());
  const current = readFileBrowserPreferences();
  const nextFavorites = current.favorites.filter(
    (entry) => !(entry.hostId === normHost && entry.path === normPath),
  );
  if (nextFavorites.length === current.favorites.length) return true;
  return writeFileBrowserPreferences(
    { ...current, favorites: nextFavorites },
    { favorites: nextFavorites },
  );
}

export function setLocationAlias(hostId: string, path: string, alias: string): boolean {
  const normHost = hostId.trim() || "local";
  const normPath = canonicalLocationPath(path.trim());
  if (!normPath) return false;
  const current = readFileBrowserPreferences();
  const key = hostLocationAliasKey(normHost, normPath);
  const trimmed = alias.trim();
  const nextAliases = trimmed
    ? { ...current.aliases, [key]: trimmed }
    : Object.fromEntries(
        Object.entries(current.aliases).filter(([existingKey]) => existingKey !== key),
      );
  return writeFileBrowserPreferences(
    { ...current, aliases: nextAliases },
    { aliases: nextAliases },
  );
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

export function useFileBrowserPreferences(): FileBrowserPreferences {
  return useSyncExternalStore(
    subscribeFileBrowserPreferences,
    readFileBrowserPreferences,
    () => DEFAULT_FILE_BROWSER_PREFERENCES,
  );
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
