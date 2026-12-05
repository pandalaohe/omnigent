import { useRef } from "react";
import {
  LEGACY_BOARD_ROUTE_VIEW_KEY,
  hasTaskBoardLegacyFallback,
  readTaskBoardCache,
} from "@/lib/userPreferencesSync";
import { useBoardPreferences } from "./taskBoardPreferences";

export const ROUTE_VIEW_KEY = LEGACY_BOARD_ROUTE_VIEW_KEY;
export interface RoutePins {
  groups: string[];
  tasks: string[];
}
export interface RouteViewSettings {
  scope: "unfinished" | "all";
  rows: "compact" | "final";
  pins: RoutePins;
}
export const routeViewDefaults: RouteViewSettings = {
  scope: "unfinished",
  rows: "compact",
  pins: { groups: [], tasks: [] },
};
const strings = (value: unknown) =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
export function readRouteView(): RouteViewSettings {
  try {
    const synced = readTaskBoardCache();
    const legacy = hasTaskBoardLegacyFallback()
      ? JSON.parse(localStorage.getItem(ROUTE_VIEW_KEY) ?? "{}")
      : {};
    const value = synced === null ? {} : JSON.parse(synced);
    return {
      scope: (value?.routeScope ?? legacy?.scope) === "all" ? "all" : "unfinished",
      rows: (value?.routeRows ?? legacy?.rows) === "final" ? "final" : "compact",
      pins: {
        groups: strings((value?.pins ?? legacy?.pins)?.groups),
        tasks: strings((value?.pins ?? legacy?.pins)?.tasks),
      },
    };
  } catch {
    return routeViewDefaults;
  }
}
export function useRouteViewSettings() {
  const [preferences, save, storage] = useBoardPreferences();
  const settings =
    storage === "memory"
      ? { scope: preferences.routeScope, rows: preferences.routeRows, pins: preferences.pins }
      : readRouteView();
  const update = (patch: Partial<RouteViewSettings>) => {
    save({
      ...(patch.scope && { routeScope: patch.scope }),
      ...(patch.rows && { routeRows: patch.rows }),
      ...(patch.pins && { pins: patch.pins }),
    });
  };
  return [settings, update] as const;
}

export function toggleRoutePin(pins: RoutePins, kind: keyof RoutePins, id: string, pin: boolean) {
  if (pins[kind].includes(id) === pin) return pins;
  return {
    ...pins,
    [kind]: pin ? [...pins[kind], id] : pins[kind].filter((entry) => entry !== id),
  };
}

/** Replace the reordered slots while leaving lanes from other pages, filters and modes in place. */
export function mergeRouteLaneOrder(previous: string[], current: string[], reordered: string[]) {
  const ids = new Set(reordered);
  let index = 0;
  return [...new Set([...previous, ...current])].map((id) =>
    ids.has(id) ? reordered[index++] : id,
  );
}

/** Keep the previous array while every element is the same object, so memoized work survives. */
export function useStableList<T>(list: T[]): T[] {
  const previous = useRef(list);
  const last = previous.current;
  if (last !== list && (last.length !== list.length || list.some((item, i) => item !== last[i])))
    previous.current = list;
  return previous.current;
}
