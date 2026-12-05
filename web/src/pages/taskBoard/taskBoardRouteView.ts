import { useCallback, useRef, useState } from "react";

export const ROUTE_VIEW_KEY = "omnigent.taskBoard.routeView";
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
    const value = JSON.parse(localStorage.getItem(ROUTE_VIEW_KEY) ?? "{}");
    return {
      scope: value?.scope === "all" ? "all" : "unfinished",
      rows: value?.rows === "final" ? "final" : "compact",
      pins: { groups: strings(value?.pins?.groups), tasks: strings(value?.pins?.tasks) },
    };
  } catch {
    return routeViewDefaults;
  }
}
/** Browser-local route view choices; a storage failure keeps them for this page only. */
export function useRouteViewSettings() {
  const [settings, setSettings] = useState(readRouteView);
  const update = useCallback((patch: Partial<RouteViewSettings>) => {
    setSettings((current) => {
      const next = { ...current, ...patch };
      try {
        localStorage.setItem(ROUTE_VIEW_KEY, JSON.stringify(next));
      } catch {
        // Private windows and full storage keep the choice in memory.
      }
      return next;
    });
  }, []);
  return [settings, update] as const;
}

/** Keep the previous array while every element is the same object, so memoized work survives. */
export function useStableList<T>(list: T[]): T[] {
  const previous = useRef(list);
  const last = previous.current;
  if (last !== list && (last.length !== list.length || list.some((item, i) => item !== last[i])))
    previous.current = list;
  return previous.current;
}
