import { useSyncExternalStore } from "react";

import type { Host } from "@/hooks/useHosts";
import { hostLabel } from "@/pages/taskBoard/boardTags";
import {
  readTaskBoardCache,
  TASK_BOARD_PREFERENCES_EVENT,
  TASK_BOARD_STORAGE_KEY,
} from "@/lib/userPreferencesSync";

/**
 * Host short names from the task board's Settings → Hosts, keyed by host id.
 * The synced `task_board` namespace owns them, so every surface that shows a
 * host name reads the same map and follows a live edit.
 */
export type HostAliases = Record<string, string>;

/** No aliases configured: every label keeps its fallback. */
export const NO_HOST_ALIASES: HostAliases = {};

const EMPTY_ALIAS = "";

// `readTaskBoardCache` picks shared or tab-local storage from these two keys, so
// a change in either makes the parsed map belong to someone else. Mirrors the
// private constants in `lib/userPreferencesSync.ts`.
const PREFERENCE_OWNER_KEY = "omnigent:user-preferences-owner";
const BOARD_TAB_SCOPE_KEY = "omnigent:task-board-tab-owner";

function parseAliases(): HostAliases {
  try {
    const saved = JSON.parse(readTaskBoardCache() ?? "{}") as unknown;
    const aliases =
      saved && typeof saved === "object" && !Array.isArray(saved)
        ? (saved as { hostAliases?: unknown }).hostAliases
        : undefined;
    if (!aliases || typeof aliases !== "object" || Array.isArray(aliases)) return NO_HOST_ALIASES;
    return Object.fromEntries(
      Object.entries(aliases).filter(
        (entry): entry is [string, string] => typeof entry[1] === "string" && entry[1] !== "",
      ),
    );
  } catch {
    return NO_HOST_ALIASES;
  }
}

function sameAliases(left: HostAliases, right: HostAliases): boolean {
  const keys = Object.keys(left);
  if (keys.length !== Object.keys(right).length) return false;
  return keys.every((key) => Object.hasOwn(right, key) && left[key] === right[key]);
}

/** Which preference owner this tab would read the board cache for. */
function ownerIdentity(): string {
  return `${window.localStorage.getItem(PREFERENCE_OWNER_KEY) ?? ""}\u0000${
    window.sessionStorage.getItem(BOARD_TAB_SCOPE_KEY) ?? ""
  }`;
}

// One cache read serves every mounted surface: one listener set, one parsed map,
// the same object identity while the aliases are unchanged, and one string per
// host, so a row whose host was not edited does not re-render.
let aliases: HostAliases = NO_HOST_ALIASES;
let servedOwner: string | null = null;
let stale = true;
const listeners = new Set<() => void>();

function read(): HostAliases {
  servedOwner = ownerIdentity();
  stale = false;
  return parseAliases();
}

function refresh() {
  const next = read();
  if (sameAliases(aliases, next)) return;
  aliases = next;
  for (const listener of listeners) listener();
}

function onStorage(event: StorageEvent) {
  // Only the keys that can carry host aliases, or change which owner's cache is
  // read. `key === null` is `clear()`.
  if (
    event.key === null ||
    event.key === TASK_BOARD_STORAGE_KEY ||
    event.key === PREFERENCE_OWNER_KEY ||
    event.key === BOARD_TAB_SCOPE_KEY
  ) {
    refresh();
  }
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  if (listeners.size === 1) {
    // Live board edits publish their own event; another tab's write arrives as
    // storage. Installed for the first subscriber only, and read there: later
    // subscribers reuse the map.
    window.addEventListener(TASK_BOARD_PREFERENCES_EVENT, refresh);
    window.addEventListener("storage", onStorage);
    refresh();
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) {
      window.removeEventListener(TASK_BOARD_PREFERENCES_EVENT, refresh);
      window.removeEventListener("storage", onStorage);
      // A remount must not serve a map parsed for the previous owner.
      stale = true;
    }
  };
}

function mapSnapshot(): HostAliases {
  // Reading here keeps the first render after a remount, or after an owner
  // switch, from showing the previous owner's aliases; the value is a plain
  // cache read, so doing it in the snapshot is cheap and deterministic.
  if (stale || servedOwner !== ownerIdentity()) aliases = read();
  return aliases;
}

function aliasSnapshot(hostId: string | null): string {
  return mapSnapshot()[hostId ?? ""] ?? EMPTY_ALIAS;
}

/** Subscribe a surface to the board's host aliases; re-renders only on a real edit. */
export function useHostAliases(): HostAliases {
  return useSyncExternalStore(subscribe, mapSnapshot, () => NO_HOST_ALIASES);
}

/**
 * One host's configured alias, or `""`. A row subscribes to its own host, so an
 * edit to another host's alias leaves it alone.
 */
export function useHostAlias(hostId: string | null | undefined): string {
  const id = hostId ?? null;
  return useSyncExternalStore(
    subscribe,
    () => aliasSnapshot(id),
    () => EMPTY_ALIAS,
  );
}

/**
 * A host name as the user set it up: the alias when they made one, else the
 * first DNS label. `fallback` stands in only when the host itself is unknown (an
 * id the client never resolved) or is a provider-managed sandbox, whose label
 * names the provider rather than the machine.
 */
export function hostShortLabel(host: Host | undefined, alias: string, fallback: string): string {
  if (!host || host.sandbox_provider) return fallback;
  return (
    hostLabel({ id: host.host_id, name: host.name }, alias ? { [host.host_id]: alias } : {}) ||
    fallback
  );
}

/** Drop the shared subscription state between tests. */
export function resetHostAliasesForTest() {
  aliases = NO_HOST_ALIASES;
  servedOwner = null;
  stale = true;
}
