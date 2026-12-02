/**
 * Tracks the currently open file in the active Files place (tabs or classic viewer) per
 * conversation, manages one-message dismissal state, and records generated `[Viewing: <path>]`
 * suffixes so recall/retry paths restore only authored text.
 */

import { useSyncExternalStore } from "react";

import { readSendViewingMarker } from "./fileBrowserPreferences";
import { readComposerDraft, type StoredReplyDraft } from "./replyDraft";

/** Target file surfaced in the composer's Viewing chip and outgoing marker. */
export type ViewingTarget =
  | { kind: "workspace"; path: string }
  // Server shared-folder form (`shared:<folder id>/<path>`) waits for shared-folder UI/server support.
  | { kind: "shared"; folderId: string; path: string };

/** Recorded one-shot chip dismissal scoped to a single session + normalized file key. */
export interface ViewingDismissal {
  key: string;
  nonce: number;
}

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
const dismissedTargets = new Map<string, ViewingDismissal>();
const listenersBySession = new Map<string, Set<() => void>>();
const sentViewingBySession = new Map<string, Map<string, SentViewingSource>>();
let dismissNonceSeq = 0;

function notifySessionListeners(conversationId: string): void {
  const listeners = listenersBySession.get(conversationId);
  if (!listeners) return;
  for (const listener of [...listeners]) listener();
}

function expireDismissalIfTargetChanged(conversationId: string): boolean {
  const current = dismissedTargets.get(conversationId);
  if (!current) return false;
  const raw = readLiveRawViewingTarget(conversationId);
  const rawKey = raw ? formatViewingTargetPath(raw) : null;
  if (current.key === rawKey) return false;
  dismissedTargets.delete(conversationId);
  return true;
}

/** Normalize a string path or structured target, returning null when blank. */
export function normalizeViewingTarget(
  target: ViewingTarget | string | null | undefined,
): ViewingTarget | null {
  if (!target) return null;
  if (typeof target === "string") {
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
  const clearedDismissal = expireDismissalIfTargetChanged(conversationId);
  if (hadEntry && sameViewingTarget(previous, normalized) && !clearedDismissal) return;
  notifySessionListeners(conversationId);
}

/** Publish the classic file viewer's active file for `source`; `null` explicitly means closed. */
export function publishClassicViewingTarget(
  source: symbol,
  conversationId: string,
  rawPath: string | null | undefined,
): void {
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
    expireDismissalIfTargetChanged(previous.conversationId);
    notifySessionListeners(previous.conversationId);
  }
  expireDismissalIfTargetChanged(conversationId);
  notifySessionListeners(conversationId);
}

/** Remove the classic file viewer registration for `source` when unmounted or switching to tabs. */
export function clearClassicViewingTarget(source: symbol): void {
  const previous = classicTargets.get(source);
  if (!previous) return;
  classicTargets.delete(source);
  expireDismissalIfTargetChanged(previous.conversationId);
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
 * Current raw open file for `conversationId`, before applying user setting or dismissal.
 * Classic viewer state (including `null`) takes precedence over stale tabs state.
 */
export function readLiveRawViewingTarget(conversationId: string | undefined): ViewingTarget | null {
  if (!conversationId) return null;
  const classic = readClassicViewingTarget(conversationId);
  if (classic.present) return classic.target;
  return publishedTargets.get(conversationId) ?? null;
}

/**
 * Resolve the effective viewing target for delivery in `conversationId` right now:
 * honors `file_browser.sendViewingMarker` and skips when `suppressedKey` or (unless
 * `ignoreComposerDismissal` is set for queued sends) the active dismissal matches.
 */
export function readEffectiveViewingTarget(
  conversationId: string | null | undefined,
  options: { suppressedKey?: string | null; ignoreComposerDismissal?: boolean } = {},
): ViewingTarget | null {
  if (!conversationId || !readSendViewingMarker()) return null;
  const raw = readLiveRawViewingTarget(conversationId);
  if (!raw) return null;
  const key = formatViewingTargetPath(raw);
  if (options.suppressedKey != null && options.suppressedKey === key) return null;
  if (!options.ignoreComposerDismissal && dismissedTargets.get(conversationId)?.key === key) {
    return null;
  }
  return raw;
}

/** Dismiss the viewing marker for the next outgoing message in `conversationId`. */
export function dismissViewingTargetForMessage(
  conversationId: string,
  target: ViewingTarget,
): ViewingDismissal {
  const key = formatViewingTargetPath(target);
  const existing = dismissedTargets.get(conversationId);
  if (existing && existing.key === key) return existing;
  dismissNonceSeq += 1;
  const record: ViewingDismissal = { key, nonce: dismissNonceSeq };
  dismissedTargets.set(conversationId, record);
  notifySessionListeners(conversationId);
  return record;
}

/** Re-arm a dismissal when a failed or queued message is recalled while its file is still active. */
export function dismissViewingTargetKeyIfCurrent(
  conversationId: string,
  key: string | null | undefined,
): void {
  if (!key || !readSendViewingMarker()) return;
  const raw = readLiveRawViewingTarget(conversationId);
  if (!raw || formatViewingTargetPath(raw) !== key) return;
  dismissViewingTargetForMessage(conversationId, raw);
}

/** Clear any one-message dismissal in `conversationId`. */
export function clearViewingTargetDismissal(conversationId: string): void {
  if (!dismissedTargets.delete(conversationId)) return;
  notifySessionListeners(conversationId);
}

/** Clear dismissal only when it still matches the expected file key (and optional nonce). */
export function clearViewingTargetDismissalIfMatching(
  conversationId: string | null | undefined,
  key?: string | null,
  nonce?: number,
): void {
  if (!conversationId || !key) return;
  const current = dismissedTargets.get(conversationId);
  if (!current || current.key !== key) return;
  if (nonce !== undefined && current.nonce !== nonce) return;
  dismissedTargets.delete(conversationId);
  notifySessionListeners(conversationId);
}

/** Read the current dismissal record (`key` + `nonce`) for `conversationId`, if active. */
export function readViewingDismissalRecord(
  conversationId: string | undefined,
): ViewingDismissal | null {
  if (!conversationId) return null;
  return dismissedTargets.get(conversationId) ?? null;
}

/** Read the dismissed viewing-path key for `conversationId`, if one is currently active. */
export function readDismissedViewingTargetKey(conversationId: string | undefined): string | null {
  return readViewingDismissalRecord(conversationId)?.key ?? null;
}

/** Subscribe reactively to the dismissed viewing-path key for `conversationId`. */
export function useDismissedViewingTargetKey(conversationId: string | undefined): string | null {
  return useSyncExternalStore(
    (listener) => subscribePublishedViewingTarget(conversationId, listener),
    () => readDismissedViewingTargetKey(conversationId),
    () => null,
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

/** Clear all published viewing targets, dismissals and tracked metadata in tests. */
export function resetActiveViewingTargetsForTests(): void {
  const sessionIds = new Set([...listenersBySession.keys()]);
  for (const entry of classicTargets.values()) sessionIds.add(entry.conversationId);
  publishedTargets.clear();
  classicTargets.clear();
  dismissedTargets.clear();
  sentViewingBySession.clear();
  dismissNonceSeq = 0;
  writeStoredSentViewing({});
  for (const sessionId of sessionIds) {
    notifySessionListeners(sessionId);
  }
}
