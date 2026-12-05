import { useEffect, useState } from "react";

import type { Host } from "@/hooks/useHosts";
import { hostLabel } from "@/pages/taskBoard/boardTags";
import { readTaskBoardCache, TASK_BOARD_PREFERENCES_EVENT } from "@/lib/userPreferencesSync";

/**
 * Host short names from the task board's Settings → Hosts, keyed by host id.
 * The synced `task_board` namespace owns them, so every surface that shows a
 * host name reads the same map and follows a live edit.
 */
export type HostAliases = Record<string, string>;

function readHostAliases(): HostAliases {
  try {
    const saved = JSON.parse(readTaskBoardCache() ?? "{}") as unknown;
    const aliases =
      saved && typeof saved === "object" && !Array.isArray(saved)
        ? (saved as { hostAliases?: unknown }).hostAliases
        : undefined;
    if (!aliases || typeof aliases !== "object" || Array.isArray(aliases)) return {};
    return Object.fromEntries(
      Object.entries(aliases).filter(
        (entry): entry is [string, string] => typeof entry[1] === "string" && entry[1] !== "",
      ),
    );
  } catch {
    return {};
  }
}

export function useHostAliases(): HostAliases {
  const [aliases, setAliases] = useState(readHostAliases);
  useEffect(() => {
    const refresh = () => setAliases(readHostAliases());
    window.addEventListener(TASK_BOARD_PREFERENCES_EVENT, refresh);
    window.addEventListener("storage", refresh);
    return () => {
      window.removeEventListener(TASK_BOARD_PREFERENCES_EVENT, refresh);
      window.removeEventListener("storage", refresh);
    };
  }, []);
  return aliases;
}

/**
 * A host name as the user set it up. A registered host shows its alias or the
 * first DNS label; everything else keeps `fallback`, because an unresolved
 * host reaches these surfaces as a raw host id and still has to identify the
 * machine, and a sandbox host's label is a provider name, not a host name.
 */
export function hostShortLabel(
  host: Host | undefined,
  aliases: HostAliases,
  fallback: string,
): string {
  if (!host || host.sandbox_provider) return fallback;
  return hostLabel({ id: host.host_id, name: host.name }, aliases) || fallback;
}
