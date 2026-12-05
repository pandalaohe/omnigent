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

const EMPTY_ALIASES = NO_HOST_ALIASES;

function parseAliases(): HostAliases {
  try {
    const saved = JSON.parse(readTaskBoardCache() ?? "{}") as unknown;
    const aliases =
      saved && typeof saved === "object" && !Array.isArray(saved)
        ? (saved as { hostAliases?: unknown }).hostAliases
        : undefined;
    if (!aliases || typeof aliases !== "object" || Array.isArray(aliases)) return EMPTY_ALIASES;
    return Object.fromEntries(
      Object.entries(aliases).filter(
        (entry): entry is [string, string] => typeof entry[1] === "string" && entry[1] !== "",
      ),
    );
  } catch {
    return EMPTY_ALIASES;
  }
}

function sameAliases(left: HostAliases, right: HostAliases): boolean {
  const keys = Object.keys(left);
  if (keys.length !== Object.keys(right).length) return false;
  return keys.every((key) => Object.hasOwn(right, key) && left[key] === right[key]);
}

// One cache read serves every mounted row: one listener set, one parsed map,
// and the same object identity while the aliases are unchanged, so a row only
// re-renders when the alias it shows actually moved. Installed on first use.
let aliases: HostAliases = EMPTY_ALIASES;
let initialized = false;
const listeners = new Set<() => void>();

function refresh() {
  const next = parseAliases();
  if (!initialized) {
    initialized = true;
    aliases = next;
  } else if (!sameAliases(aliases, next)) {
    aliases = next;
  }
  for (const listener of listeners) listener();
}

function onStorage(event: StorageEvent) {
  if (event.key === null || event.key === TASK_BOARD_STORAGE_KEY) refresh();
}

function subscribe(listener: () => void) {
  if (listeners.size === 0) {
    // Live board edits publish their own event; another tab's write arrives as
    // storage. Both are filtered to the keys that can carry host aliases.
    window.addEventListener(TASK_BOARD_PREFERENCES_EVENT, refresh);
    window.addEventListener("storage", onStorage);
  }
  listeners.add(listener);
  refresh();
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) {
      window.removeEventListener(TASK_BOARD_PREFERENCES_EVENT, refresh);
      window.removeEventListener("storage", onStorage);
    }
  };
}

function getAliases(): HostAliases {
  return aliases;
}

/** Subscribe a surface to the board's host aliases; re-renders only on a real edit. */
export function useHostAliases(): HostAliases {
  return useSyncExternalStore(subscribe, getAliases, () => EMPTY_ALIASES);
}

/**
 * A host name as the user set it up. A registered host shows its alias or the
 * first DNS label; everything else keeps `fallback`, because an unresolved
 * host reaches these surfaces as a raw host id and still has to identify the
 * machine, and a sandbox host's label is a provider name, not a host name.
 */
export function hostShortLabel(
  host: Host | undefined,
  hostAliases: HostAliases,
  fallback: string,
): string {
  if (!host || host.sandbox_provider) return fallback;
  return hostLabel({ id: host.host_id, name: host.name }, hostAliases) || fallback;
}

/** Drop the shared subscription state between tests. */
export function resetHostAliasesForTest() {
  aliases = EMPTY_ALIASES;
  initialized = false;
}
