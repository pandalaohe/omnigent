/**
 * Tracks the currently open file in the active Files place (tabs or classic viewer) per
 * conversation, manages the session's inclusion choice, and records generated `[Viewing: <path>]`
 * suffixes so recall/retry paths restore only authored text.
 */

import { useSyncExternalStore } from "react";

import { readAvailableViewingMarkerMode, type ViewingMarkerMode } from "./fileBrowserPreferences";
import { readComposerDraft, type StoredReplyDraft } from "./replyDraft";
import { parseServerFolderPath } from "./serverFolderPaths";
import { isStorageEventFor } from "./storedChoicePreference";

/** Target file surfaced in the composer's Viewing chip and outgoing marker. */
export type ViewingTarget =
  | { kind: "workspace"; path: string }
  // Server shared-folder form (`shared:<folder id>/<path>`) waits for shared-folder UI/server support.
  | { kind: "shared"; folderId: string; path: string };

/** Pre-marker authored payload recorded for `Edit and resend` of a sent bubble. */
export interface SentViewingSource {
  text: string;
  replyDraft?: StoredReplyDraft;
  generatedMarker: string;
}

const SENT_VIEWING_STORAGE_KEY = "omnigent.sentViewingSources";
const MAX_SENT_VIEWING_PER_SESSION = 100;

const publishedTargets = new Map<string, ViewingTarget | null>();
const classicTargets = new Map<symbol, { conversationId: string; target: ViewingTarget | null }>();
const viewingSourceModes = new Map<symbol, "tabs" | "classic">();
const viewingChoices = new Map<string, { included: boolean; persisted: boolean }>();
const VIEWING_CHOICE_STORAGE_PREFIX = "omnigent.viewingIncluded:";
const listenersBySession = new Map<string, Set<() => void>>();
const modeListeners = new Set<() => void>();
const sentViewingBySession = new Map<string, Map<string, SentViewingSource>>();

function notifySessionListeners(conversationId: string): void {
  const listeners = listenersBySession.get(conversationId);
  if (!listeners) return;
  for (const listener of [...listeners]) listener();
}

// Keep this tab's fallback current even when a conversation has no mounted composer.
if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    const { key, newValue } = event;
    if (key !== null && !key.startsWith(VIEWING_CHOICE_STORAGE_PREFIX)) return;
    if (!isStorageEventFor(event, key ?? "")) return;
    if (key === null) {
      viewingChoices.clear();
      for (const conversationId of [...listenersBySession.keys()]) {
        notifySessionListeners(conversationId);
      }
      return;
    }
    const conversationId = key.slice(VIEWING_CHOICE_STORAGE_PREFIX.length);
    if (newValue === "true" || newValue === "false") {
      viewingChoices.set(conversationId, { included: newValue === "true", persisted: true });
    } else {
      viewingChoices.delete(conversationId);
    }
    notifySessionListeners(conversationId);
  });
}

function notifyModeListeners(): void {
  for (const listener of [...modeListeners]) listener();
}

/** Normalize a string path or structured target, returning null when blank. */
export function normalizeViewingTarget(
  target: ViewingTarget | string | null | undefined,
): ViewingTarget | null {
  if (!target) return null;
  if (typeof target === "string") {
    const serverPath = parseServerFolderPath(target.trim());
    if (serverPath) {
      return {
        kind: "shared",
        folderId: serverPath.folderId,
        path: serverPath.relativePath,
      };
    }
    return target.trim().length > 0 ? { kind: "workspace", path: target } : null;
  }
  if (target.kind === "workspace") {
    return target.path.trim().length > 0 ? target : null;
  }
  return target.folderId.trim().length > 0 ? target : null;
}

/** Compare two viewing targets for semantic equality. */
export function sameViewingTarget(
  a: ViewingTarget | null | undefined,
  b: ViewingTarget | null | undefined,
): boolean {
  const left = a ?? null;
  const right = b ?? null;
  if (left === right) return true;
  if (!left || !right || left.kind !== right.kind) return false;
  if (left.kind === "workspace" && right.kind === "workspace") {
    return left.path === right.path;
  }
  if (left.kind === "shared" && right.kind === "shared") {
    return left.folderId === right.folderId && left.path === right.path;
  }
  return false;
}

/** Display path for a Viewing target (`<path>` for workspace, `shared:<folderId>/<path>` for server). */
export function formatViewingTargetPath(target: ViewingTarget): string {
  if (target.kind === "workspace") return target.path;
  const trimmedPath = target.path.replace(/^\/+/, "");
  return trimmedPath ? `shared:${target.folderId}/${trimmedPath}` : `shared:${target.folderId}`;
}

/** Format `[Viewing: <path>]` for an outgoing message, or null when no target is active. */
export function formatViewingMarker(
  target: ViewingTarget | string | null | undefined,
): string | null {
  const normalized = normalizeViewingTarget(target);
  return normalized ? `[Viewing: ${formatViewingTargetPath(normalized)}]` : null;
}

/**
 * Derive a session's active viewing target from a WorkspaceTabs place.
 *
 * Only active `files` places with a concrete file `path` qualify; directories, diffs,
 * pull requests, terminals, and closed tabs produce `null`. Once the Files place exposes
 * a shared-folder origin, map that source into `{ kind: "shared", ... }` here.
 */
export function viewingTargetFromWorkspacePlace(
  place: { kind: string; path?: string } | null | undefined,
): ViewingTarget | null {
  if (!place || place.kind !== "files") return null;
  return normalizeViewingTarget(place.path);
}

/** Publish the current active Files place target from the workspace tabs store. */
export function publishActiveViewingTarget(
  conversationId: string,
  target: ViewingTarget | null,
): void {
  const normalized = normalizeViewingTarget(target);
  const previous = publishedTargets.get(conversationId) ?? null;
  const hadEntry = publishedTargets.has(conversationId);
  publishedTargets.set(conversationId, normalized);
  if (hadEntry && sameViewingTarget(previous, normalized)) return;
  notifySessionListeners(conversationId);
}

/** True while any mounted shell/pane is running the classic single-file viewer mode. */
export function hasActiveClassicViewingSource(): boolean {
  for (const mode of viewingSourceModes.values()) {
    if (mode === "classic") return true;
  }
  return false;
}

/** Subscribe reactively to whether any classic viewer source is currently active. */
export function useIsClassicViewingActive(): boolean {
  return useSyncExternalStore(
    (listener) => {
      modeListeners.add(listener);
      return () => {
        modeListeners.delete(listener);
      };
    },
    () => hasActiveClassicViewingSource(),
    () => false,
  );
}

/** Record whether `source` is currently backed by `"tabs"` or `"classic"` viewing. */
export function setViewingSourceMode(source: symbol, mode: "tabs" | "classic"): void {
  const prevActive = hasActiveClassicViewingSource();
  if (viewingSourceModes.get(source) === mode) return;
  viewingSourceModes.set(source, mode);
  if (prevActive !== hasActiveClassicViewingSource()) {
    notifyModeListeners();
  }
}

/** Unregister a viewing source cleanly when its hosting shell/pane unmounts. */
export function clearViewingSourceMode(source: symbol): void {
  const prevActive = hasActiveClassicViewingSource();
  if (!viewingSourceModes.delete(source)) return;
  if (prevActive !== hasActiveClassicViewingSource()) {
    notifyModeListeners();
  }
}

/** Publish the classic file viewer's active file for `source`; `null` explicitly means closed. */
export function publishClassicViewingTarget(
  source: symbol,
  conversationId: string,
  rawPath: string | null | undefined,
): void {
  setViewingSourceMode(source, "classic");
  if (rawPath === undefined) {
    clearClassicViewingTarget(source);
    return;
  }
  const previous = classicTargets.get(source);
  const normalized = normalizeViewingTarget(rawPath);
  if (
    previous &&
    previous.conversationId === conversationId &&
    sameViewingTarget(previous.target, normalized)
  ) {
    return;
  }
  // Re-insert so the most recently updated mounted classic provider sits last.
  classicTargets.delete(source);
  classicTargets.set(source, { conversationId, target: normalized });
  if (previous && previous.conversationId !== conversationId) {
    notifySessionListeners(previous.conversationId);
  }
  notifySessionListeners(conversationId);
}

/** Remove the classic file viewer registration for `source` when navigating away or closing. */
export function clearClassicViewingTarget(source: symbol): void {
  const previous = classicTargets.get(source);
  if (!previous) return;
  classicTargets.delete(source);
  notifySessionListeners(previous.conversationId);
}

/** Read the authoritative classic viewer target for `conversationId`, if a classic viewer is active. */
export function readClassicViewingTarget(conversationId: string): {
  present: boolean;
  target: ViewingTarget | null;
} {
  let match: { present: boolean; target: ViewingTarget | null } = {
    present: false,
    target: null,
  };
  for (const entry of classicTargets.values()) {
    if (entry.conversationId === conversationId) {
      match = { present: true, target: entry.target };
    }
  }
  return match;
}

/**
 * Current raw open file for `conversationId`, before applying the inclusion choice.
 * When classic mode is active (`classicTargets` or registered classic source), never fall
 * back to stale cached `publishedTargets` when no classic target is open for `conversationId`.
 */
export function readLiveRawViewingTarget(conversationId: string | undefined): ViewingTarget | null {
  if (!conversationId) return null;
  const classic = readClassicViewingTarget(conversationId);
  if (classic.present) return classic.target;
  if (hasActiveClassicViewingSource()) return null;
  return publishedTargets.get(conversationId) ?? null;
}

/** Resolve the live file using the submitted choice, or the current choice for older sends. */
export function readEffectiveViewingTarget(
  conversationId: string | null | undefined,
  options: { suppressed?: boolean } = {},
): ViewingTarget | null {
  if (!conversationId) return null;
  const mode = readAvailableViewingMarkerMode();
  if (mode === null || mode === "hidden") return null;
  const included =
    options.suppressed === undefined
      ? readSessionViewingChoice(conversationId, mode)
      : !options.suppressed;
  return included ? readLiveRawViewingTarget(conversationId) : null;
}

function viewingChoiceStorageKey(conversationId: string): string {
  return VIEWING_CHOICE_STORAGE_PREFIX + conversationId;
}

function storeViewingChoice(conversationId: string, included: boolean): void {
  let persisted = false;
  try {
    window.localStorage.setItem(viewingChoiceStorageKey(conversationId), String(included));
    persisted = true;
  } catch {
    // Keep the choice in this tab when storage refuses the write.
  }
  viewingChoices.set(conversationId, { included, persisted });
}

export function setViewingIncluded(conversationId: string, included: boolean): void {
  storeViewingChoice(conversationId, included);
  notifySessionListeners(conversationId);
}

function readSessionViewingChoice(conversationId: string, mode: ViewingMarkerMode): boolean {
  const known = viewingChoices.get(conversationId);
  if (known && !known.persisted) return known.included;
  try {
    const stored = window.localStorage.getItem(viewingChoiceStorageKey(conversationId));
    if (stored === "true" || stored === "false") {
      const included = stored === "true";
      if (known?.included !== included) {
        viewingChoices.set(conversationId, { included, persisted: true });
      }
      return included;
    }
  } catch {
    // An unreadable key may still hold a choice. Only initialize it after a successful read.
    return known?.included ?? mode === "checked";
  }
  const included = mode === "checked";
  storeViewingChoice(conversationId, included);
  return included;
}

export function isViewingIncluded(conversationId: string | undefined): boolean {
  if (!conversationId) return false;
  const mode = readAvailableViewingMarkerMode();
  if (mode === null) return false;
  return readSessionViewingChoice(conversationId, mode) && mode !== "hidden";
}

export function useIsViewingIncluded(conversationId: string | undefined): boolean {
  return useSyncExternalStore(
    (listener) => subscribePublishedViewingTarget(conversationId, listener),
    () => isViewingIncluded(conversationId),
    () => false,
  );
}

/** True once a workspace-tabs store has published at least one snapshot for `conversationId`. */
export function hasPublishedViewingTarget(conversationId: string): boolean {
  return publishedTargets.has(conversationId);
}

/** Snapshot the currently published viewing target for `conversationId`. */
export function readPublishedViewingTarget(
  conversationId: string | undefined,
): ViewingTarget | null {
  if (!conversationId) return null;
  return publishedTargets.get(conversationId) ?? null;
}

/** Subscribe to viewing-target changes for `conversationId`. */
export function subscribePublishedViewingTarget(
  conversationId: string | undefined,
  listener: () => void,
): () => void {
  if (!conversationId) return () => {};
  let set = listenersBySession.get(conversationId);
  if (!set) {
    set = new Set();
    listenersBySession.set(conversationId, set);
  }
  set.add(listener);
  return () => {
    set?.delete(listener);
    if (set && set.size === 0) listenersBySession.delete(conversationId);
  };
}

/** Subscribe reactively to the workspace-tabs active Files place target for `conversationId`. */
export function usePublishedViewingTarget(
  conversationId: string | undefined,
): ViewingTarget | null {
  return useSyncExternalStore(
    (listener) => subscribePublishedViewingTarget(conversationId, listener),
    () => readPublishedViewingTarget(conversationId),
    () => null,
  );
}

function readStoredSentViewing(): Record<string, Record<string, SentViewingSource>> {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.sessionStorage.getItem(SENT_VIEWING_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return {};
    const out: Record<string, Record<string, SentViewingSource>> = {};
    for (const [sessionId, sessionMap] of Object.entries(parsed)) {
      if (typeof sessionMap !== "object" || sessionMap === null || Array.isArray(sessionMap)) {
        continue;
      }
      const valid: Record<string, SentViewingSource> = {};
      for (const [id, entry] of Object.entries(sessionMap)) {
        const draft = readComposerDraft(entry);
        const generatedMarker =
          typeof entry === "object" &&
          entry !== null &&
          typeof (entry as { generatedMarker?: unknown }).generatedMarker === "string"
            ? (entry as { generatedMarker: string }).generatedMarker
            : null;
        if (draft && generatedMarker) {
          valid[id] = {
            text: draft.text,
            ...(draft.replyDraft ? { replyDraft: draft.replyDraft } : {}),
            generatedMarker,
          };
        }
      }
      if (Object.keys(valid).length > 0) out[sessionId] = valid;
    }
    return out;
  } catch {
    return {};
  }
}

function writeStoredSentViewing(data: Record<string, Record<string, SentViewingSource>>): void {
  if (typeof window === "undefined") return;
  try {
    if (Object.keys(data).length === 0) window.sessionStorage.removeItem(SENT_VIEWING_STORAGE_KEY);
    else window.sessionStorage.setItem(SENT_VIEWING_STORAGE_KEY, JSON.stringify(data));
  } catch {
    // Non-fatal under quota pressure.
  }
}

/**
 * Record pre-marker authored text for a sent message across all IDs that may
 * refer to it (`tempId`, `stableId`, `pendingId`, `itemId`, `webStableId`).
 */
export function recordSentViewingSource(
  conversationId: string | null | undefined,
  ids: readonly (string | null | undefined)[],
  source: SentViewingSource | undefined,
): void {
  if (!conversationId || !source) return;
  const cleanIds = ids.filter((id): id is string => typeof id === "string" && id.length > 0);
  if (cleanIds.length === 0) return;
  let sessionMap = sentViewingBySession.get(conversationId);
  if (!sessionMap) {
    sessionMap = new Map();
    const stored = readStoredSentViewing()[conversationId];
    if (stored) {
      for (const [key, value] of Object.entries(stored)) sessionMap.set(key, value);
    }
    sentViewingBySession.set(conversationId, sessionMap);
  }
  for (const id of cleanIds) {
    sessionMap.delete(id);
    sessionMap.set(id, source);
  }
  while (sessionMap.size > MAX_SENT_VIEWING_PER_SESSION) {
    const oldest = sessionMap.keys().next().value;
    if (oldest === undefined) break;
    sessionMap.delete(oldest);
  }
  const all = readStoredSentViewing();
  all[conversationId] = Object.fromEntries(sessionMap.entries());
  writeStoredSentViewing(all);
}

/** Look up the pre-marker draft tracked for a sent user bubble by any of its known IDs. */
export function lookupSentViewingSource(
  conversationId: string | null | undefined,
  ids: readonly (string | null | undefined)[],
): SentViewingSource | null {
  if (!conversationId) return null;
  let sessionMap = sentViewingBySession.get(conversationId);
  if (!sessionMap) {
    const stored = readStoredSentViewing()[conversationId];
    if (!stored) return null;
    sessionMap = new Map(Object.entries(stored));
    sentViewingBySession.set(conversationId, sessionMap);
  }
  for (const id of ids) {
    if (!id) continue;
    const hit = sessionMap.get(id);
    if (hit) return hit;
  }
  return null;
}

/** Clear all published viewing targets, inclusion choices and tracked metadata in tests. */
export function resetActiveViewingTargetsForTests(): void {
  const sessionIds = new Set([...listenersBySession.keys()]);
  for (const entry of classicTargets.values()) sessionIds.add(entry.conversationId);
  publishedTargets.clear();
  classicTargets.clear();
  viewingSourceModes.clear();
  for (const key of Object.keys(window.localStorage)) {
    if (key.startsWith(VIEWING_CHOICE_STORAGE_PREFIX)) window.localStorage.removeItem(key);
  }
  viewingChoices.clear();
  sentViewingBySession.clear();
  writeStoredSentViewing({});
  for (const sessionId of sessionIds) {
    notifySessionListeners(sessionId);
  }
  notifyModeListeners();
}
