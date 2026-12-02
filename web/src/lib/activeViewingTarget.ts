/**
 * Tracks the currently open file in the active Files place per conversation and formats
 * `[Viewing: <path>]` markers for outgoing user messages.
 */

import { useSyncExternalStore } from "react";

import type { StoredReplyDraft } from "./replyDraft";

/** Target file surfaced in the composer's Viewing chip and outgoing marker. */
export type ViewingTarget =
  | { kind: "workspace"; path: string }
  // Server shared-folder form (`shared:<folder id>/<path>`) waits for shared-folder UI/server support.
  | { kind: "shared"; folderId: string; path: string };

const publishedTargets = new Map<string, ViewingTarget | null>();
const dismissedTargetKeys = new Map<string, string>();
const listenersBySession = new Map<string, Set<() => void>>();

function notifySessionListeners(conversationId: string): void {
  const listeners = listenersBySession.get(conversationId);
  if (!listeners) return;
  for (const listener of [...listeners]) listener();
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

const TRAILING_VIEWING_MARKER_RE = /(?:\r?\n\r?\n|^)\[Viewing:\s*[^\r\n\]]+\]\s*$/;

/** Remove a trailing `[Viewing: ...]` marker appended by a prior send when recalling text. */
export function stripTrailingViewingMarker(text: string): string {
  if (!text.includes("[Viewing:")) return text;
  return text.replace(TRAILING_VIEWING_MARKER_RE, "");
}

/** Strip a trailing `[Viewing: ...]` marker from both `text` and a matching `replyDraft`. */
export function stripTrailingViewingMarkerFromDraft(
  text: string,
  replyDraft?: StoredReplyDraft,
): { text: string; replyDraft?: StoredReplyDraft } {
  const strippedText = stripTrailingViewingMarker(text);
  if (strippedText === text) return { text, replyDraft };
  if (!replyDraft) return { text: strippedText, replyDraft: undefined };
  return {
    text: strippedText,
    replyDraft: {
      ...replyDraft,
      text: stripTrailingViewingMarker(replyDraft.text),
    },
  };
}

/** Publish the current active Files place target for `conversationId`. */
export function publishActiveViewingTarget(
  conversationId: string,
  target: ViewingTarget | null,
): void {
  const normalized = normalizeViewingTarget(target);
  const nextKey = normalized ? formatViewingTargetPath(normalized) : null;
  const dismissedKey = dismissedTargetKeys.get(conversationId);
  const clearedDismissal = dismissedKey !== undefined && dismissedKey !== nextKey;
  if (clearedDismissal) {
    dismissedTargetKeys.delete(conversationId);
  }
  const previous = publishedTargets.get(conversationId) ?? null;
  const hadEntry = publishedTargets.has(conversationId);
  if (hadEntry && sameViewingTarget(previous, normalized) && !clearedDismissal) return;
  publishedTargets.set(conversationId, normalized);
  notifySessionListeners(conversationId);
}

/** Dismiss the viewing marker for the next outgoing message in `conversationId`. */
export function dismissViewingTargetForMessage(
  conversationId: string,
  target: ViewingTarget,
): void {
  const key = formatViewingTargetPath(target);
  if (dismissedTargetKeys.get(conversationId) === key) return;
  dismissedTargetKeys.set(conversationId, key);
  notifySessionListeners(conversationId);
}

/** Clear any one-message dismissal in `conversationId` when its target changed or closed, or after send. */
export function clearViewingTargetDismissal(conversationId: string): void {
  if (!dismissedTargetKeys.delete(conversationId)) return;
  notifySessionListeners(conversationId);
}

/** Read the dismissed viewing-path key for `conversationId`, if one is currently active. */
export function readDismissedViewingTargetKey(conversationId: string | undefined): string | null {
  if (!conversationId) return null;
  return dismissedTargetKeys.get(conversationId) ?? null;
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

/** Clear all published viewing targets in tests. */
export function resetActiveViewingTargetsForTests(): void {
  const sessionIds = [...listenersBySession.keys()];
  publishedTargets.clear();
  dismissedTargetKeys.clear();
  for (const sessionId of sessionIds) {
    notifySessionListeners(sessionId);
  }
}
